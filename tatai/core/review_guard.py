"""Read-only review guard, tiered diff packet builder, review tier classifier, and cache freshness helpers."""

from __future__ import annotations

import json
import math
import os
import re
import shlex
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


_UNTRACKED_FULL_PREVIEW_MAX_CHARS = 4000
_UNTRACKED_SKELETON_MAX_CHARS = 2400
_UNTRACKED_MAX_READ_BYTES = 131072
_JS_TS_EXTS = frozenset({'.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs'})
_RUST_JAVA_SWIFT_EXTS = frozenset({'.rs', '.java', '.kt', '.kts', '.swift'})
_MD_EXTS = frozenset({'.md', '.markdown'})


def _resolve_diff_base(cwd: str, base_ref: str | None) -> list[str]:
    if not base_ref:
        return []
    head_proc = _run_git(cwd, ['rev-parse', 'HEAD'])
    current_head = (head_proc.stdout or '').strip() if head_proc and head_proc.returncode == 0 else ''
    if current_head and base_ref != current_head:
        return [base_ref]
    return []


def _list_untracked_rel_paths(cwd: str, rel_paths: list[str]) -> list[str]:
    if not rel_paths:
        return []
    proc = _run_git(cwd, ['ls-files', '--others', '--exclude-standard', '-z', '--', *rel_paths])
    if proc is None or proc.returncode != 0:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in (proc.stdout or '').split('\0'):
        upath = raw.strip()
        if upath and upath not in seen:
            seen.add(upath)
            out.append(upath)
    return out


def _is_import_line(stripped: str, ext: str, *, in_go_import_block: bool) -> tuple[bool, bool]:
    if ext == '.go':
        if in_go_import_block:
            if stripped.startswith(')'):
                return True, False
            return bool(stripped and not stripped.startswith('//')), True
        if stripped.startswith('package '):
            return True, False
        if stripped.startswith('import ('):
            return True, True
        if stripped.startswith('import '):
            return True, False
        return False, False
    if stripped.startswith(('import ', 'from ', 'use ', 'package ')):
        return True, False
    if ext in _JS_TS_EXTS and stripped.startswith('export ') and ' from ' in stripped:
        return True, False
    if ext in _JS_TS_EXTS and '= require(' in stripped:
        return True, False
    return False, False


def _is_structural_signature_line(line: str, ext: str) -> bool:
    stripped = line.lstrip()
    if not stripped or stripped.startswith(('#', '//', '/*', '*', '"""', "'''")):
        if ext in _MD_EXTS and stripped.startswith(('# ', '## ', '### ')):
            return True
        return False
    if ext == '.py':
        return stripped.startswith(('class ', 'def ', 'async def '))
    if ext == '.go':
        return stripped.startswith(('func ', 'type '))
    if ext in _JS_TS_EXTS:
        if stripped.startswith(('function ', 'async function ', 'class ', 'interface ', 'type ', 'enum ')):
            return True
        if stripped.startswith('export ') and ' from ' not in stripped:
            return stripped.startswith((
                'export default ',
                'export function ',
                'export async function ',
                'export class ',
                'export abstract class ',
                'export interface ',
                'export type ',
                'export enum ',
                'export const ',
            ))
        if stripped.startswith('const ') and ('=> ' in stripped or '=>' in stripped or '= function' in stripped):
            return True
        return False
    if ext in _RUST_JAVA_SWIFT_EXTS:
        return stripped.startswith((
            'pub fn ',
            'pub async fn ',
            'fn ',
            'async fn ',
            'pub struct ',
            'struct ',
            'impl ',
            'trait ',
            'pub trait ',
            'pub enum ',
            'enum ',
            'pub mod ',
            'public class ',
            'class ',
            'interface ',
            'fun ',
            'protocol ',
            'extension ',
        ))
    return stripped.startswith((
        'class ',
        'def ',
        'async def ',
        'func ',
        'type ',
        'function ',
        'async function ',
        'interface ',
        'export ',
        'struct ',
    ))


def _format_untracked_skeleton(
    upath: str,
    lines: list[str],
    *,
    file_size: int,
    truncated_read: bool,
    max_chars: int = _UNTRACKED_SKELETON_MAX_CHARS,
) -> str:
    total_lines = len(lines)
    ext = os.path.splitext(upath)[1].lower()
    size_desc = f'超过 {total_lines} 行，{file_size} 字节' if truncated_read else f'共 {total_lines} 行，{file_size} 字节'
    header = (
        f'--- /dev/null\n+++ b/{upath}\n'
        f'@@ -0,0 +1,{total_lines} @@ 新建大文件结构骨架预览（{size_desc}；完整实现请按行号定向读取）'
    )

    import_lines: list[str] = []
    sig_lines: list[str] = []
    in_go_import = False
    for idx, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if idx <= 120:
            is_imp, in_go_import = _is_import_line(stripped, ext, in_go_import_block=in_go_import)
            if is_imp:
                import_lines.append(f'L{idx}: {raw_line.rstrip()[:140]}')
                continue
        if _is_structural_signature_line(raw_line, ext):
            sig_lines.append(f'L{idx}: {raw_line.rstrip()[:140]}')

    parts: list[str] = [header]
    used = len(header)

    def _append_section(title: str, entries: list[str], section_cap: int, omitted_label: str) -> None:
        nonlocal used
        if not entries:
            return
        remaining = max_chars - used - 2  # account for '\n\n' or '\n'
        budget = min(section_cap, remaining)
        if budget <= len(title) + 20:
            return
        chosen: list[str] = [title]
        sec_len = len(title)
        omitted = 0
        for idx, item in enumerate(entries):
            reserve = 40 if idx < len(entries) - 1 else 0
            if sec_len + 1 + len(item) + reserve > budget:
                omitted = len(entries) - idx
                break
            chosen.append(item)
            sec_len += 1 + len(item)
        if omitted > 0:
            chosen.append(f'...（其余 {omitted} {omitted_label}）')
        block = '\n'.join(chosen)
        parts.append(block)
        used += 1 + len(block)

    _append_section('[顶部导入]', import_lines[:12], 450, '条导入已省略')
    _append_section('[结构定义骨架]', sig_lines, 1200, '个符号已省略')

    head_count = min(6, total_lines)
    tail_start = max(head_count, total_lines - 5)
    preview_entries = [f'L{i}: {lines[i - 1].rstrip()[:120]}' for i in range(1, head_count + 1)]
    if tail_start > head_count:
        preview_entries.append('...')
        preview_entries.extend(
            f'L{i}: {lines[i - 1].rstrip()[:120]}' for i in range(tail_start + 1, total_lines + 1)
        )
    _append_section('[文件首尾预览]', preview_entries, max(200, max_chars - used), '行预览已省略')

    assembled = '\n'.join(parts)
    if len(assembled) <= max_chars:
        return assembled
    suffix = '\n...（骨架预览已截断）'
    clipped = assembled[:max(0, max_chars - len(suffix))].rsplit('\n', 1)[0].rstrip()
    return (clipped + suffix)[:max_chars]


def _render_untracked_file_block(cwd: str, upath: str) -> tuple[str, int]:
    full = os.path.join(cwd, upath)
    if not os.path.isfile(full):
        return '', 0
    try:
        file_size = os.path.getsize(full)
        with open(full, 'rb') as fh:
            raw_bytes = fh.read(_UNTRACKED_MAX_READ_BYTES)
    except OSError:
        return '', 0

    if b'\x00' in raw_bytes[:8192]:
        return f'--- /dev/null\n+++ b/{upath}\n（二进制新建文件，已省略内容）', 0

    text = raw_bytes.decode('utf-8', errors='replace')
    lines = text.splitlines()
    truncated_read = file_size > len(raw_bytes)
    if not truncated_read and len(text) <= _UNTRACKED_FULL_PREVIEW_MAX_CHARS:
        numbered = '\n'.join(f'+{ln}' for ln in lines)
        return f'--- /dev/null\n+++ b/{upath}\n{numbered}', len(lines)

    skeleton = _format_untracked_skeleton(
        upath,
        lines,
        file_size=file_size,
        truncated_read=truncated_read,
    )
    return skeleton, len(lines)


def _collect_untracked_section(cwd: str, rel_paths: list[str]) -> str:
    untracked_paths = _list_untracked_rel_paths(cwd, rel_paths)
    untracked_blocks: list[str] = []
    for upath in untracked_paths:
        block, _ = _render_untracked_file_block(cwd, upath)
        if block:
            untracked_blocks.append(block)

    if not untracked_blocks:
        return ''
    return '新建未跟踪文件预览：\n' + '\n\n'.join(untracked_blocks)


def _extract_diff_section_path(header_line: str, body_lines: list[str], rel_paths_set: set[str]) -> str | None:
    rest = header_line[len('diff --git '):].rstrip('\r\n')
    if rest.startswith('a/') and len(rest) >= 5 and (len(rest) - 5) % 2 == 0:
        half = (len(rest) - 5) // 2
        left = rest[2:2 + half]
        sep = rest[2 + half:2 + half + 3]
        right = rest[2 + half + 3:]
        if sep == ' b/' and left == right and left in rel_paths_set:
            return left

    candidates: list[str] = []
    try:
        tokens = shlex.split(rest)
    except ValueError:
        tokens = rest.split()
    if len(tokens) >= 2:
        b_tok = tokens[1][2:] if tokens[1].startswith('b/') else tokens[1]
        a_tok = tokens[0][2:] if tokens[0].startswith('a/') else tokens[0]
        candidates.extend((b_tok, a_tok))

    for line in body_lines[:8]:
        sline = line.rstrip('\r\n')
        if sline.startswith('+++ b/'):
            candidates.insert(0, sline[6:])
        elif sline.startswith('--- a/'):
            candidates.append(sline[6:])
        elif sline.startswith('rename to '):
            candidates.insert(0, sline[10:])
        elif sline.startswith('rename from '):
            candidates.append(sline[12:])

    for cand in candidates:
        norm = cand.strip().strip('"').replace('\\', '/')
        if norm in rel_paths_set:
            return norm
    return None


def _parse_function_context_sizes(diff_text: str, rel_paths_set: set[str]) -> dict[str, int]:
    sizes: dict[str, int] = {}
    if not diff_text:
        return sizes

    current_header: str | None = None
    current_lines: list[str] = []

    def _flush() -> None:
        if current_header is None:
            return
        matched = _extract_diff_section_path(current_header, current_lines[1:], rel_paths_set)
        if matched:
            sizes[matched] = sizes.get(matched, 0) + sum(len(ln) for ln in current_lines)

    for line in diff_text.splitlines(keepends=True):
        if line.startswith('diff --git '):
            _flush()
            current_header = line
            current_lines = [line]
        elif current_header is not None:
            current_lines.append(line)
    _flush()
    return sizes


def estimate_file_diff_bytes(
    cwd: str | None,
    paths: Any,
    *,
    base_ref: str | None = None,
) -> dict[str, int]:
    """Estimate per-file function-context diff char sizes for repo-relative paths."""
    if not cwd or not os.path.isdir(cwd) or not paths:
        return {}
    clean_paths = _clean_unique_paths(paths)
    if not clean_paths:
        return {}
    rel_paths, _ = _split_repo_paths(cwd, clean_paths)
    if not rel_paths:
        return {}

    diff_base = _resolve_diff_base(cwd, base_ref)
    diff_proc = _run_git(cwd, ['diff', '--function-context', *diff_base, '--', *rel_paths], timeout=5.0)
    if diff_proc is None or diff_proc.returncode != 0:
        return {}

    rel_set = set(rel_paths)
    estimates: dict[str, int] = {p: 0 for p in rel_paths}
    parsed = _parse_function_context_sizes(diff_proc.stdout or '', rel_set)
    estimates.update(parsed)

    for upath in _list_untracked_rel_paths(cwd, rel_paths):
        if upath in rel_set and estimates.get(upath, 0) == 0:
            block, _ = _render_untracked_file_block(cwd, upath)
            estimates[upath] = len(block)

    return estimates


def _map_clean_paths_to_rel(cwd: str | None, clean_paths: list[str]) -> dict[str, str | None]:
    has_cwd = bool(cwd and os.path.isdir(cwd))
    mapping: dict[str, str | None] = {}
    for clean in clean_paths:
        norm = os.path.normpath(clean)
        if not os.path.isabs(norm) and norm not in {'.', '..'} and not norm.startswith('../'):
            mapping[clean] = norm
        elif has_cwd and cwd:
            mapping[clean] = _relative_path(cwd, clean)
        else:
            mapping[clean] = None
    return mapping


def _collect_numstat_line_counts(
    cwd: str,
    rel_paths: list[str],
    diff_base: list[str],
) -> dict[str, int]:
    if not rel_paths:
        return {}
    proc = _run_git(cwd, ['diff', '--numstat', '-z', *diff_base, '--', *rel_paths], timeout=5.0)
    if proc is None or proc.returncode != 0:
        return {}
    counts: dict[str, int] = {}
    tokens = (proc.stdout or '').split('\0')
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if not tok:
            idx += 1
            continue
        parts = tok.split('\t', 2)
        if len(parts) != 3:
            idx += 1
            continue
        added_s, removed_s, path_s = parts
        changed = (int(added_s) if added_s.isdigit() else 0) + (int(removed_s) if removed_s.isdigit() else 0)
        if path_s == '':
            old_path = tokens[idx + 1] if idx + 1 < len(tokens) else ''
            new_path = tokens[idx + 2] if idx + 2 < len(tokens) else ''
            target = new_path or old_path
            if target:
                counts[target] = counts.get(target, 0) + changed
            idx += 3
        else:
            counts[path_s] = counts.get(path_s, 0) + changed
            idx += 1
    return counts


def _source_test_stem(path: str) -> tuple[bool, str]:
    clean = path.replace('\\', '/').lstrip('./')
    base = clean.rsplit('/', 1)[-1]
    lower = base.lower()
    if lower.startswith('test_') and lower.endswith('.py'):
        return True, lower[5:-3]
    if lower.endswith('_test.py'):
        return True, lower[:-8]
    if lower.endswith('_test.go'):
        return True, lower[:-8]
    if lower.endswith('_test.rs'):
        return True, lower[:-8]
    for marker in ('.test.', '.spec.'):
        if marker in lower:
            return True, lower.split(marker, 1)[0]
    for suffix in ('Test.java', 'Test.kt', 'Tests.swift'):
        if base.endswith(suffix):
            return True, base[:-len(suffix)].lower()
    stem, ext = os.path.splitext(lower)
    if ext in {'.py', '.go', '.rs', '.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs', '.java', '.kt', '.swift'}:
        return False, stem
    return False, ''


def _build_pack_units(
    clean_paths: list[str],
    weights: dict[str, int],
    target_budget: int,
) -> list[tuple[int, int, list[int]]]:
    stems: list[tuple[bool, str]] = [_source_test_stem(p) for p in clean_paths]
    source_by_stem: dict[str, list[int]] = {}
    for idx, (is_test, stem) in enumerate(stems):
        if not is_test and stem:
            source_by_stem.setdefault(stem, []).append(idx)

    paired_tests: dict[int, list[int]] = {}
    for idx, (is_test, stem) in enumerate(stems):
        if not is_test or not stem:
            continue
        candidates = source_by_stem.get(stem) or []
        if not candidates:
            continue
        # Prefer same directory when multiple source files share a stem.
        test_dir = os.path.dirname(clean_paths[idx].replace('\\', '/'))
        src_idx = next(
            (c for c in candidates if os.path.dirname(clean_paths[c].replace('\\', '/')) == test_dir),
            candidates[0],
        )
        paired_tests.setdefault(src_idx, []).append(idx)

    units: list[tuple[int, int, list[int]]] = []
    for src_idx, test_indices in paired_tests.items():
        group_indices = [src_idx]
        group_weight = weights[clean_paths[src_idx]]
        for t_idx in test_indices:
            t_weight = weights[clean_paths[t_idx]]
            if group_weight + t_weight <= target_budget:
                group_indices.append(t_idx)
                group_weight += t_weight
        if len(group_indices) > 1:
            group_indices.sort()
            units.append((group_weight, group_indices[0], group_indices))

    grouped = {idx for _, _, idxs in units for idx in idxs}
    for idx, path in enumerate(clean_paths):
        if idx not in grouped:
            units.append((weights[path], idx, [idx]))

    return units


def plan_review_shards_by_diff_budget(
    cwd: str | None,
    paths: Any,
    *,
    base_ref: str | None = None,
    max_files: int = 8,
    max_lines: int = 500,
    max_packet_chars: int = 24000,
    max_shards: int = 3,
) -> list[list[str]]:
    """Plan deterministic review file shards sized so each shard fits function_context."""
    clean_paths = _clean_unique_paths(paths)
    if not clean_paths:
        return []
    if len(clean_paths) <= 1:
        return [clean_paths]

    eff_max_files = max(1, int(max_files))
    eff_max_lines = max(1, int(max_lines))
    eff_max_packet_chars = max(1, int(max_packet_chars))
    eff_max_shards = max(1, int(max_shards))
    if eff_max_shards <= 1:
        return [clean_paths]

    target_budget = max(4000, int(eff_max_packet_chars * 0.80))

    rel_map = _map_clean_paths_to_rel(cwd, clean_paths)
    rel_paths = [rel for rel in dict.fromkeys(rel_map.values()) if rel]
    est_by_rel = estimate_file_diff_bytes(cwd, rel_paths, base_ref=base_ref) if rel_paths else {}

    weights: dict[str, int] = {}
    line_counts: dict[str, int] = {}
    if cwd and os.path.isdir(cwd) and rel_paths:
        diff_base = _resolve_diff_base(cwd, base_ref)
        numstat = _collect_numstat_line_counts(cwd, rel_paths, diff_base)
        untracked_lines: dict[str, int] = {}
        for upath in _list_untracked_rel_paths(cwd, rel_paths):
            if upath not in numstat:
                _, u_lines = _render_untracked_file_block(cwd, upath)
                untracked_lines[upath] = u_lines
        for clean in clean_paths:
            rel = rel_map[clean]
            weights[clean] = est_by_rel.get(rel, 0) if rel else 0
            if rel:
                line_counts[clean] = numstat.get(rel, untracked_lines.get(rel, 0))
            else:
                line_counts[clean] = 0
    else:
        for clean in clean_paths:
            weights[clean] = 0
            line_counts[clean] = 0

    total_est_chars = sum(weights.values())
    total_lines = sum(line_counts.values())

    oversized = (
        len(clean_paths) > eff_max_files
        or (len(clean_paths) >= 4 and total_lines > eff_max_lines)
        or (len(clean_paths) >= 2 and total_est_chars > target_budget)
    )
    if not oversized:
        return [clean_paths]

    shard_count = min(
        eff_max_shards,
        len(clean_paths),
        max(
            2,
            math.ceil(total_est_chars / target_budget) if total_est_chars > 0 else 2,
            math.ceil(len(clean_paths) / eff_max_files),
        ),
    )
    if shard_count <= 1:
        return [clean_paths]

    units = _build_pack_units(clean_paths, weights, target_budget)
    # If pairing collapsed all files into fewer units than needed (e.g. > max_files all sharing a stem),
    # fall back to individual files so sharding can still separate them cleanly.
    if len(units) < 2:
        units = [(weights[p], idx, [idx]) for idx, p in enumerate(clean_paths)]

    units.sort(key=lambda item: (-item[0], item[1]))
    bins: list[dict[str, Any]] = [{'weight': 0, 'indices': []} for _ in range(shard_count)]
    for unit_weight, _, unit_indices in units:
        eligible = [b for b in bins if len(b['indices']) + len(unit_indices) <= eff_max_files]
        pool = eligible or bins
        chosen = min(pool, key=lambda b: (b['weight'], len(b['indices'])))
        chosen['weight'] += unit_weight
        chosen['indices'].extend(unit_indices)

    non_empty = [sorted(b['indices']) for b in bins if b['indices']]
    non_empty.sort(key=lambda idxs: idxs[0])
    return [[clean_paths[idx] for idx in idxs] for idxs in non_empty]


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

    diff_base = _resolve_diff_base(cwd, base_ref)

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
