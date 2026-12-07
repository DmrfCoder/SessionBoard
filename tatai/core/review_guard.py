"""Read-only review guard, tiered diff packet builder, review tier classifier, and cache freshness helpers."""

import json
import os
import re
import subprocess
import time
from typing import Any, Callable

from tatai.core.write_attribution import _DELETION_SUFFIX, _external_path, _relative_path

_REASON_SKILL_MANUAL_BLOCKED = (
    '当前为封闭只读代码审查模式，严禁读取技能手册或宿主全局配置文档；请直接依据差异包与目标源码完成审查。'
)
_REASON_WRITE_TOOL_BLOCKED = '当前为只读代码审查模式，严禁修改、新建或删除文件。'

_WRITE_TOOL_NAMES = frozenset({
    'write_file',
    'edit_file',
    'write_to_file',
    'replace_file_content',
    'multi_replace_file_content',
    'write',
    'edit',
    'multiedit',
    'notebookedit',
    'apply_patch',
    'create_file',
    'delete_file',
})

_SHELL_TOOL_NAMES = frozenset({
    'run_command',
    'send_command_input',
    'bash',
    'exec_command',
    'shell',
    'shell_command',
    'command_status',
    'write_stdin',
    'terminal',
    'container.exec',
})

_PATH_KEYS_LOWER = frozenset({
    'path',
    'file_path',
    'targetfile',
    'target_file',
    'absolutepath',
    'absolute_path',
    'searchpath',
    'search_path',
    'directorypath',
    'directory_path',
    'searchdirectory',
    'search_directory',
    'cwd',
    'paths',
    'files',
})

_CMD_KEYS_LOWER = frozenset({'commandline', 'command', 'cmd'})

_SHELL_BLOCKED_REF_RE = re.compile(
    r'(?:^|[\s"\'=`:;/\\~$])'
    r'(?:\.agents/skills|\.gemini|\.claude/(?:skills|plugins)|\.codex/skills)'
    r'(?=$|[\s"\'`:;/\\])'
    r'|(?:^|[\s/"\'\\=])skill\.md(?=$|[\s"\'`;|&>])',
    re.IGNORECASE,
)

_LOW_RISK_DOC_EXTS = ('.md', '.markdown', '.txt', '.rst', '.adoc')
_LOW_RISK_STYLE_EXTS = ('.css', '.scss', '.less')
_LOW_RISK_TEST_SUFFIXES = ('_test.py', '_test.go', '_test.rs')
_LOW_RISK_TEST_CASE_SUFFIXES = ('Test.java', 'Test.kt', 'Tests.swift')

_REVIEW_DEEP_RISK_RE = re.compile(
    r'(?<![a-z0-9])(?:'
    r'auth(?:n|z|enticat[a-z]*|oriz[a-z]*)?|oauth[a-z0-9]*|'
    r'security|sanitiz[a-z]*|mask[-_ ]?canary|redact[a-z]*|desensitiz[a-z]*|'
    r'mutex[a-z]*|(?:dead|spin|rw)?locks?|migrations?|schemas?|sandbox[a-z]*|csp|'
    r'sql[-_ ]?inject[a-z]*|xxe|ssrf|csrf|xss|'
    r'secrets?|credentials?|private[-_ ]?keys?|deploy[a-z]*|'
    r'hook[-_ ]?polic(?:y|ies)|pre[-_ ]?tool[-_ ]?use'
    r')(?![a-z0-9])'
    r'|脱敏|安全漏洞|安全边界|鉴权|权限绕过|并发|死锁',
    re.IGNORECASE,
)

_TRUNCATION_MARKER_STAT = (
    '\n...（diff 内容已截断，仅保留前段；上方 git diff --stat 变更统计完整，'
    '请仅定向读取具体被截断的 hunk，切勿整文件通读未变更内容）'
)
_TRUNCATION_MARKER_SHORT = '\n...（diff 内容已截断，仅保留前段）'


def _allow_result() -> dict[str, Any]:
    return {'allow': True, 'reason': '', 'code': 'allow'}


def _deny_result(code: str, reason: str) -> dict[str, Any]:
    return {'allow': False, 'reason': reason, 'code': code}


def _parse_tool_input(tool_input: Any) -> tuple[dict[str, Any], str]:
    if isinstance(tool_input, dict):
        return tool_input, ''
    if isinstance(tool_input, str):
        raw = tool_input.strip()
        if not raw:
            return {}, ''
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {}, raw
        if isinstance(parsed, dict):
            return parsed, ''
        return {}, ''
    return {}, ''


def _collect_paths_from_value(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value.strip():
            out.append(value.strip())
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict):
                _extract_input_paths(item, out)


def _extract_input_paths(payload: dict[str, Any], out: list[str]) -> None:
    for key, val in payload.items():
        if str(key).lower() in _PATH_KEYS_LOWER:
            _collect_paths_from_value(val, out)


def _extract_input_commands(payload: dict[str, Any]) -> list[str]:
    cmds: list[str] = []
    for key, val in payload.items():
        if str(key).lower() in _CMD_KEYS_LOWER and isinstance(val, str) and val.strip():
            cmds.append(val.strip())
    return cmds


def _normalize_target_path(raw_path: str, base_cwd: str | None = None) -> list[str]:
    expanded = os.path.expanduser(raw_path).replace('\\', '/')
    candidates = [os.path.normpath(expanded).replace('\\', '/')]
    if base_cwd and not os.path.isabs(expanded):
        expanded_cwd = os.path.expanduser(base_cwd).replace('\\', '/')
        joined = os.path.normpath(os.path.join(expanded_cwd, expanded)).replace('\\', '/')
        candidates.append(joined)
    return candidates


def _is_blocked_skill_or_config_path(raw_path: str, base_cwd: str | None = None) -> bool:
    for norm in _normalize_target_path(raw_path, base_cwd=base_cwd):
        lower = norm.lower()
        if os.path.basename(lower) == 'skill.md':
            return True
        for prefix in ('/.agents/skills', '/.gemini', '/.claude/skills', '/.claude/plugins', '/.codex/skills'):
            if f'{prefix}/' in lower or lower.endswith(prefix):
                return True
            rel_prefix = prefix.lstrip('/')
            if lower == rel_prefix or lower.startswith(f'{rel_prefix}/'):
                return True
    return False


def evaluate_review_tool_call(
    tool_name: Any,
    tool_input: Any,
    *,
    cwd: str | None = None,
    scope_paths: Any = None,
) -> dict[str, Any]:
    """Evaluate a tool call in closed read-only review mode.

    Blocks write/edit tools unconditionally, and blocks file/search/list/shell
    access to skill manuals (SKILL.md) or host global agent/plugin configs while
    allowing legitimate repo reads, searches, git inspection, and targeted tests.
    """
    del scope_paths  # Reserved for caller compatibility; cross-file repo reads remain allowed.
    name = str(tool_name or '').strip().lower()
    if name.startswith('functions.'):
        name = name[len('functions.'):]

    if name in _WRITE_TOOL_NAMES:
        return _deny_result('review_write_tool_blocked', _REASON_WRITE_TOOL_BLOCKED)

    payload, raw_fallback = _parse_tool_input(tool_input)
    payload_cwd = next(
        (str(val).strip() for key, val in payload.items() if str(key).lower() == 'cwd' and isinstance(val, str) and val.strip()),
        None,
    )
    effective_cwd = payload_cwd or (cwd.strip() if isinstance(cwd, str) and cwd.strip() else None)

    paths: list[str] = []
    _extract_input_paths(payload, paths)
    for path_val in paths:
        if _is_blocked_skill_or_config_path(path_val, base_cwd=effective_cwd):
            return _deny_result('review_skill_manual_blocked', _REASON_SKILL_MANUAL_BLOCKED)

    commands = _extract_input_commands(payload)
    if name in _SHELL_TOOL_NAMES and raw_fallback:
        commands.append(raw_fallback)
    for cmd in commands:
        if _SHELL_BLOCKED_REF_RE.search(cmd):
            return _deny_result('review_skill_manual_blocked', _REASON_SKILL_MANUAL_BLOCKED)

    return _allow_result()


def _clean_unique_paths(paths: Any) -> list[str]:
    seen: dict[str, None] = {}
    for entry in paths or ():
        clean = str(entry or '').removesuffix(_DELETION_SUFFIX).strip()
        if clean and clean not in seen:
            seen[clean] = None
    return list(seen)


def _split_repo_paths(cwd: str, clean_paths: list[str]) -> tuple[list[str], list[str]]:
    rel_paths: list[str] = []
    external_paths: list[str] = []
    seen_rel: set[str] = set()
    seen_ext: set[str] = set()
    for clean in clean_paths:
        norm = os.path.normpath(clean)
        if not os.path.isabs(norm) and norm not in {'.', '..'} and not norm.startswith('../'):
            if norm not in seen_rel:
                seen_rel.add(norm)
                rel_paths.append(norm)
        elif rel := _relative_path(cwd, clean):
            if rel not in seen_rel:
                seen_rel.add(rel)
                rel_paths.append(rel)
        else:
            ext = _external_path(cwd, clean) or clean
            if ext not in seen_ext:
                seen_ext.add(ext)
                external_paths.append(ext)
    return rel_paths, external_paths


def _bound_packet_text(text: str, cap: int, *, has_stat_header: bool = False) -> tuple[str, bool]:
    if len(text) <= cap:
        return text, False
    marker = _TRUNCATION_MARKER_STAT if has_stat_header else _TRUNCATION_MARKER_SHORT
    if cap <= len(marker):
        if cap <= len(_TRUNCATION_MARKER_SHORT):
            return text[:cap], True
        return text[:cap - len(_TRUNCATION_MARKER_SHORT)].rstrip() + _TRUNCATION_MARKER_SHORT, True
    return text[:cap - len(marker)].rstrip() + marker, True


def _run_git(cwd: str, args: list[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess[str] | None:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0')
    try:
        return subprocess.run(
            ['git', '-C', cwd, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _collect_untracked_section(cwd: str, rel_paths: list[str]) -> str:
    st_proc = _run_git(cwd, ['status', '--porcelain', '--', *rel_paths])
    untracked_paths: list[str] = []
    if st_proc is not None and st_proc.returncode == 0:
        for raw_line in (st_proc.stdout or '').splitlines():
            if raw_line.startswith('?? '):
                upath = raw_line[3:].strip().strip('"')
                if upath:
                    untracked_paths.append(upath)

    untracked_blocks: list[str] = []
    for upath in untracked_paths:
        full = os.path.join(cwd, upath)
        if not os.path.isfile(full):
            continue
        try:
            with open(full, 'rb') as fh:
                raw_bytes = fh.read(6000)
        except OSError:
            continue
        if b'\x00' in raw_bytes:
            untracked_blocks.append(f'--- /dev/null\n+++ b/{upath}\n（二进制新建文件，已省略内容）')
            continue
        lines = raw_bytes.decode('utf-8', errors='replace').splitlines()
        truncated_note = ''
        if len(lines) > 120:
            lines = lines[:120]
            truncated_note = '\n...（新建文件仅展示前 120 行）'
        elif len(raw_bytes) >= 6000:
            truncated_note = '\n...（新建文件仅展示前段内容）'
        numbered = '\n'.join(f'+{ln}' for ln in lines)
        untracked_blocks.append(f'--- /dev/null\n+++ b/{upath}\n{numbered}{truncated_note}')

    if not untracked_blocks:
        return ''
    return '新建未跟踪文件预览：\n' + '\n\n'.join(untracked_blocks)


def build_function_context_diff_packet(
    cwd: str | None,
    changed_files: Any,
    *,
    max_chars: int = 24000,
    base_ref: str | None = None,
    objective_evidence: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build a tiered git diff packet preferring full function context when it fits `max_chars`."""
    if not cwd or not changed_files:
        return '', {'mode': 'empty', 'truncated': False, 'char_count': 0, 'file_count': 0}
    clean_paths = _clean_unique_paths(changed_files)
    if not clean_paths:
        return '', {'mode': 'empty', 'truncated': False, 'char_count': 0, 'file_count': 0}
    cap = max(0, int(max_chars)) if isinstance(max_chars, int) and not isinstance(max_chars, bool) else 24000
    if cap == 0:
        return '', {'mode': 'empty', 'truncated': False, 'char_count': 0, 'file_count': 0}

    evidence_text = str(objective_evidence).strip() if isinstance(objective_evidence, str) and objective_evidence.strip() else ''
    evidence_section = (
        '前置客观验证回执（同轮已执行，可直接采信，勿重复跑全套常规回归）：\n' + evidence_text[:900]
        if evidence_text
        else ''
    )

    def _make_meta(mode: str, text: str, truncated: bool) -> dict[str, Any]:
        return {
            'mode': mode,
            'truncated': truncated,
            'char_count': len(text),
            'file_count': len(clean_paths),
        }

    def _fallback_summary() -> tuple[str, dict[str, Any]]:
        lines = ['本单变更文件列表（未获取 git diff，按归因路径汇总）：']
        lines.extend(f'- {p}' for p in clean_paths[:40])
        if len(clean_paths) > 40:
            lines.append(f'...（其余 {len(clean_paths) - 40} 个文件已省略）')
        parts = [p for p in (evidence_section, '\n'.join(lines)) if p]
        bounded, truncated = _bound_packet_text('\n\n'.join(parts), cap, has_stat_header=False)
        return bounded, _make_meta('fallback', bounded, truncated)

    if not os.path.isdir(cwd):
        return _fallback_summary()

    rel_paths, external_paths = _split_repo_paths(cwd, clean_paths)
    external_section = (
        '外部路径变更：\n' + '\n'.join(f'- {p}' for p in external_paths[:20])
        if external_paths
        else ''
    )

    if not rel_paths:
        if not external_section:
            return _fallback_summary()
        parts = [p for p in (evidence_section, external_section) if p]
        bounded, truncated = _bound_packet_text('\n\n'.join(parts), cap, has_stat_header=False)
        return bounded, _make_meta('fallback', bounded, truncated)

    diff_base: list[str] = []
    if base_ref:
        head_proc = _run_git(cwd, ['rev-parse', 'HEAD'])
        current_head = (head_proc.stdout or '').strip() if head_proc and head_proc.returncode == 0 else ''
        if current_head and base_ref != current_head:
            diff_base = [base_ref]

    stat_proc = _run_git(cwd, ['diff', '--stat', *diff_base, '--', *rel_paths])
    if stat_proc is None or stat_proc.returncode != 0:
        return _fallback_summary()
    stat_out = (stat_proc.stdout or '').strip()
    stat_section = f'变更统计（git diff --stat）：\n{stat_out}' if stat_out else ''

    untracked_section = _collect_untracked_section(cwd, rel_paths)

    def _assemble(diff_header: str, diff_out: str) -> tuple[str, bool, bool]:
        diff_section = f'{diff_header}{diff_out}' if diff_out else ''
        sections = [s for s in (evidence_section, stat_section, diff_section, untracked_section, external_section) if s]
        has_content = bool(stat_section or diff_section or untracked_section or external_section)
        return '\n\n'.join(sections), bool(stat_out and diff_out), has_content

    tiers = (
        (
            'function_context',
            '--function-context',
            '代码差异（git diff --function-context，已含完整函数级上下文；未截断时请直接判定，勿重复通读整文件）：\n',
        ),
        (
            'unified_6',
            '--unified=6',
            '代码差异（git diff --unified=6）：\n',
        ),
        (
            'unified_3',
            '--unified=3',
            '代码差异（git diff --unified=3）：\n',
        ),
    )

    for idx, (mode, flag, header) in enumerate(tiers):
        diff_proc = _run_git(cwd, ['diff', flag, *diff_base, '--', *rel_paths])
        if diff_proc is None or diff_proc.returncode != 0:
            if idx == 0:
                return _fallback_summary()
            continue
        diff_out = (diff_proc.stdout or '').strip()
        assembled, has_stat_header, has_content = _assemble(header, diff_out)
        if not has_content:
            return _fallback_summary()
        if len(assembled) <= cap:
            return assembled, _make_meta(mode, assembled, False)
        if mode == 'unified_3':
            bounded, truncated = _bound_packet_text(assembled, cap, has_stat_header=has_stat_header)
            return bounded, _make_meta('unified_3', bounded, truncated)

    return _fallback_summary()


def _is_test_or_doc_path(path: str) -> bool:
    clean = str(path or '').strip().removesuffix(_DELETION_SUFFIX).replace('\\', '/').lstrip('./')
    lower = clean.lower()
    parts = lower.split('/')
    base = parts[-1]
    in_test_dir = 'tests' in parts[:-1] or '__tests__' in parts[:-1]
    if in_test_dir:
        return True
    if (base.startswith('test_') and base.endswith('.py')) or base.endswith(_LOW_RISK_TEST_SUFFIXES):
        return True
    if '.test.' in base or '.spec.' in base:
        return True
    if clean.rsplit('/', 1)[-1].endswith(_LOW_RISK_TEST_CASE_SUFFIXES):
        return True
    return base.endswith(_LOW_RISK_DOC_EXTS)


def _default_is_low_risk_path(path: str) -> bool:
    """Return True only for pure non-high-risk tests, docs, style sheets, or static locale dictionaries."""
    clean = str(path or '').strip().removesuffix(_DELETION_SUFFIX).replace('\\', '/').lstrip('./')
    if not clean or clean.endswith('/'):
        return False
    lower = clean.lower()
    basename = clean.rsplit('/', 1)[-1]
    lower_base = basename.lower()
    in_test_dir = (
        lower.startswith('tests/')
        or '/tests/' in lower
        or lower.startswith('__tests__/')
        or '/__tests__/' in lower
    )
    if '.' not in basename and not in_test_dir:
        return False
    from tatai.core import final_gate

    if final_gate.is_high_risk_path(clean) or final_gate.has_sensitive_changes([clean]):
        return False
    if in_test_dir:
        return True
    if (lower_base.startswith('test_') and lower_base.endswith('.py')) or lower_base.endswith(_LOW_RISK_TEST_SUFFIXES):
        return True
    if '.test.' in lower_base or '.spec.' in lower_base:
        return True
    if basename.endswith(_LOW_RISK_TEST_CASE_SUFFIXES):
        return True
    if lower_base.endswith(_LOW_RISK_DOC_EXTS) or lower_base.endswith(_LOW_RISK_STYLE_EXTS):
        return True
    if lower.startswith(('i18n/', 'locales/')) or '/i18n/' in lower or '/locales/' in lower:
        return True
    return False


def _matches_deep_risk_keyword(text: str) -> bool:
    if not text:
        return False
    if _REVIEW_DEEP_RISK_RE.search(text):
        return True
    camel_split = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', text)
    return bool(camel_split != text and _REVIEW_DEEP_RISK_RE.search(camel_split))


def _count_diff_changed_lines(diff_text: str) -> int:
    if not diff_text:
        return 0
    return sum(
        1
        for line in diff_text.splitlines()
        if (line.startswith('+') and not line.startswith('+++'))
        or (line.startswith('-') and not line.startswith('---'))
    )


def classify_review_tier(
    changed_files: Any,
    *,
    diff_text: str = '',
    brief: str = '',
    file_count: int | None = None,
    changed_lines: int = 0,
    review_round: int = 1,
    explicit_effort: str | None = None,
    is_low_risk_path_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Classify review rigor tier ('light' | 'standard' | 'deep') and optional effort override."""
    from tatai.core import final_gate

    clean_files = _clean_unique_paths(changed_files)
    eff_file_count = (
        file_count
        if isinstance(file_count, int) and not isinstance(file_count, bool) and file_count >= 0
        else len(clean_files)
    )
    eff_lines = (
        changed_lines
        if isinstance(changed_lines, int) and not isinstance(changed_lines, bool) and changed_lines >= 0
        else 0
    )
    if eff_lines == 0 and diff_text:
        eff_lines = _count_diff_changed_lines(diff_text)

    has_explicit_effort = bool(str(explicit_effort or '').strip())
    deep_reasons: list[str] = []

    if clean_files and final_gate.has_high_risk_changed_files(clean_files):
        deep_reasons.append('high_risk_path')
    if clean_files and final_gate.has_sensitive_changes(clean_files):
        deep_reasons.append('sensitive_path')

    non_test_paths = [p for p in clean_files if not _is_test_or_doc_path(p)]
    if any(_matches_deep_risk_keyword(p) for p in non_test_paths) or _matches_deep_risk_keyword(brief or '') or _matches_deep_risk_keyword(diff_text or ''):
        deep_reasons.append('deep_risk_keyword')

    if eff_file_count >= 5 or eff_lines > 250:
        deep_reasons.append('large_change_volume')

    if deep_reasons:
        return {
            'tier': 'deep',
            'recommended_effort': None,
            'reasons': deep_reasons,
        }

    low_risk_fn = is_low_risk_path_fn or _default_is_low_risk_path
    light_reasons: list[str] = []
    if clean_files and all(low_risk_fn(p) for p in clean_files):
        light_reasons.append('low_risk_assets')
    if (
        isinstance(review_round, int)
        and not isinstance(review_round, bool)
        and review_round >= 2
        and 0 < eff_file_count <= 3
        and 0 <= eff_lines <= 80
    ):
        light_reasons.append('rereview_micro')

    if light_reasons:
        return {
            'tier': 'light',
            'recommended_effort': None if has_explicit_effort else 'medium',
            'reasons': light_reasons,
        }

    return {
        'tier': 'standard',
        'recommended_effort': None,
        'reasons': ['standard_default'],
    }


def is_warm_review_cache_fresh(
    last_active_ts: Any,
    *,
    now: float | None = None,
    context_tokens: int = 0,
    ttl_secs: float = 600.0,
    heavy_context_tokens: int = 100000,
    heavy_ttl_secs: float = 420.0,
) -> tuple[bool, str]:
    """Check whether a warm reviewer session's KV cache is still fresh."""
    if last_active_ts is None or isinstance(last_active_ts, bool):
        return True, 'unknown_timestamp'
    try:
        ts = float(last_active_ts)
    except (TypeError, ValueError):
        return True, 'unknown_timestamp'
    if ts <= 0:
        return True, 'unknown_timestamp'

    now_ts = float(time.time() if now is None else now)
    idle_age = max(0.0, now_ts - ts)
    tokens = int(context_tokens) if isinstance(context_tokens, int) and not isinstance(context_tokens, bool) else 0
    eff_ttl = float(heavy_ttl_secs) if tokens >= int(heavy_context_tokens) else float(ttl_secs)
    if idle_age >= eff_ttl:
        return False, 'cache_expired'
    return True, 'fresh'
