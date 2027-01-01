"""Non-blocking heterogeneous background code review for completed coding turns."""
from __future__ import annotations

from collections import Counter
import logging
import os
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

import app_server_bridge
import claude_launch

from tatai.core import concurrency, final_gate, team_policy, teams

_LOG = logging.getLogger(__name__)
ASYNC_REVIEW_APP_TITLE = 'tower-async-review-probe'
ASYNC_REVIEW_TIMEOUT = 120
_GIT_TIMEOUT = 5
_MAX_UNTRACKED_FILE_BYTES = 16384
_MAX_FINDINGS = 8

ASYNC_REVIEW_APP_PREAMBLE = (
    '你是异步独立代码审查员，只读审查代码变更，严禁修改、创建或删除任何文件，'
    '严禁执行任何改变工作区或外部状态的命令。仅聚焦客观存在的 P0/P1 真实缺陷。'
)

ASYNC_REVIEW_OUTPUT_SCHEMA: dict[str, Any] = {
    'type': 'object',
    'properties': {
        'verdict': {'type': 'string', 'enum': ['CLEAN', 'ALERT']},
        'summary': {'type': 'string'},
        'findings': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'severity': {'type': 'string', 'enum': ['P0', 'P1']},
                    'file': {'type': 'string'},
                    'title': {'type': 'string'},
                    'reason': {'type': 'string'},
                    'impact': {'type': 'string'},
                    'fix_hint': {'type': 'string'},
                },
                'required': ['severity', 'file', 'title', 'reason', 'impact', 'fix_hint'],
                'additionalProperties': False,
            },
        },
    },
    'required': ['verdict', 'summary', 'findings'],
    'additionalProperties': False,
}

_jobs_lock = threading.Lock()
_active_jobs: dict[str, dict[str, Any]] = {}


def resolve_covered_async_review_alerts(root_session_id, reviewed_files, *,
                                       resolved_by='async_review_clean', cwd=None,
                                       data_dir=None) -> list[str]:
    """Resolve open alerts only when every outstanding finding file was reviewed."""
    covered = set(teams.canonicalize_workspace_paths(reviewed_files, cwd=cwd))
    if not covered:
        return []
    resolved = []
    for entry in teams.list_ledger_entries(root_session_id, data_dir=data_dir):
        meta = entry.get('meta') or {}
        if (meta.get('kind') != 'async_review_alert'
                or meta.get('status') in ('resolved', 'dismissed', 'clean')):
            continue
        findings = [f for f in meta.get('findings') or [] if isinstance(f, dict)]
        if any('file' in f for f in findings):
            files = [f.get('file') for f in findings
                     if f.get('severity') in ('P0', 'P1') and not f.get('resolved')]
        else:
            files = meta.get('checked_files') or []
        alert_files = set(teams.canonicalize_workspace_paths(files, cwd=cwd))
        alert_id = meta.get('alert_id')
        if alert_id and alert_files and alert_files.issubset(covered):
            _, changed = teams.resolve_async_review_alert(
                root_session_id, alert_id, status='resolved',
                resolved_by=resolved_by, data_dir=data_dir)
            if changed:
                resolved.append(alert_id)
    return resolved


def _run_git(cwd: str, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run a read-only git command with a tight timeout, returning None on failure."""
    try:
        return subprocess.run(
            ['git', '-C', cwd, *args],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def alert_unresolved_files(alert: dict[str, Any], *, cwd: str | None = None) -> set[str]:
    """Return outstanding high-risk finding paths, with legacy scope fallback."""
    files = [f.get('file') for f in alert.get('findings') or ()
             if isinstance(f, dict) and f.get('severity') in ('P0', 'P1')
             and not f.get('resolved') and str(f.get('file') or '').strip()]
    normalized = teams.canonicalize_workspace_paths(files, cwd=cwd)
    if not normalized:
        normalized = teams.canonicalize_workspace_paths(alert.get('checked_files') or (), cwd=cwd)
    return set(normalized)


def active_unmerged_workspace_files(cwd: str, *, base_ref: str | None = None,
                                    include_unmerged_commits: bool = True) -> set[str] | None:
    """Read dirty and unmerged paths; unknown ancestry must remain fail-closed."""
    if not cwd or not os.path.isdir(cwd):
        return None
    inside = _run_git(cwd, ['rev-parse', '--is-inside-work-tree'])
    if inside is None or inside.returncode or inside.stdout.strip() != 'true':
        return None
    files = []
    commands = [['diff', '--name-only', '-z', 'HEAD'],
                ['diff', '--name-only', '-z', '--cached'],
                ['ls-files', '-z', '--others', '--exclude-standard']]
    if include_unmerged_commits:
        if not base_ref:
            upstream = _run_git(cwd, ['rev-parse', '--verify', '@{u}'])
            if upstream is None or upstream.returncode or not upstream.stdout.strip():
                return None
            base_ref = upstream.stdout.strip()
        base = _run_git(cwd, ['merge-base', 'HEAD', base_ref])
        if base is None or base.returncode or not base.stdout.strip():
            return None
        commands.append(['diff', '--name-only', '-z', base.stdout.strip() + '...HEAD'])
    for command in commands:
        result = _run_git(cwd, command)
        if result is None or result.returncode:
            return None
        files.extend(path for path in result.stdout.split('\0') if path)
    return set(teams.canonicalize_workspace_paths(files, cwd=cwd))


def _clip_text(text: Any, limit: int) -> str:
    raw = str(text or '').strip()
    if len(raw) <= limit:
        return raw
    if limit <= 16:
        return raw[:limit]
    return raw[: limit - 12] + '\n…（已截断）'


def _format_untracked_diff(cwd: str, rel_path: str) -> tuple[str, int]:
    full_path = os.path.join(cwd, rel_path)
    if not os.path.isfile(full_path):
        return '', 0
    try:
        with open(full_path, 'rb') as fh:
            raw = fh.read(_MAX_UNTRACKED_FILE_BYTES + 1)
    except OSError:
        return '', 0
    if b'\x00' in raw:
        return '', 0
    truncated = len(raw) > _MAX_UNTRACKED_FILE_BYTES
    text = raw[:_MAX_UNTRACKED_FILE_BYTES].decode('utf-8', errors='replace')
    lines = text.splitlines()
    if not lines:
        return '', 0
    plus_lines = '\n'.join(f'+{line}' for line in lines)
    if truncated:
        plus_lines += '\n+... (truncated)'
    block = (
        f'diff --git a/{rel_path} b/{rel_path}\n'
        f'new file mode 100644\n'
        f'--- /dev/null\n'
        f'+++ b/{rel_path}\n'
        f'@@ -0,0 +1,{len(lines)} @@\n'
        f'{plus_lines}\n'
    )
    return block, len(lines)


def capture_diff_snapshot(
    cwd: str,
    *,
    changed_files: Any,
    turn_start_head: str | None = None,
    max_diff_chars: int = 48000,
) -> dict[str, Any]:
    """Capture a bounded read-only git diff snapshot scoped strictly to real code files."""
    real_files = team_policy.real_code_files_for_async_review(changed_files)
    if not real_files or not cwd or not os.path.isdir(cwd):
        return {
            'real_code_files': real_files,
            'changed_lines': 0,
            'diff_text': '',
            'head_sha': '',
            'raw_diff_chars': 0,
            'truncated': False,
        }

    head_proc = _run_git(cwd, ['rev-parse', '--verify', 'HEAD^{commit}'])
    head_sha = head_proc.stdout.strip() if head_proc and head_proc.returncode == 0 else ''

    base_ref: str | None = None
    candidate_start = str(turn_start_head or '').strip()
    if candidate_start:
        verify_proc = _run_git(cwd, ['rev-parse', '--verify', f'{candidate_start}^{{commit}}'])
        if verify_proc and verify_proc.returncode == 0:
            base_ref = verify_proc.stdout.strip()
    if not base_ref and head_sha:
        base_ref = 'HEAD'

    changed_lines = 0
    diff_chunks: list[str] = []

    if base_ref:
        numstat_proc = _run_git(cwd, ['diff', '--numstat', base_ref, '--', *real_files])
        diff_proc = _run_git(cwd, ['diff', base_ref, '--', *real_files])
    else:
        numstat_proc = _run_git(cwd, ['diff', '--numstat', '--cached', '--', *real_files])
        diff_proc = _run_git(cwd, ['diff', '--cached', '--', *real_files])

    if numstat_proc and numstat_proc.returncode == 0:
        for line in numstat_proc.stdout.splitlines():
            parts = line.split('\t', 2)
            if len(parts) < 3:
                continue
            added, deleted = parts[0].strip(), parts[1].strip()
            if added.isdigit():
                changed_lines += int(added)
            if deleted.isdigit():
                changed_lines += int(deleted)

    if diff_proc and diff_proc.returncode == 0 and diff_proc.stdout:
        diff_chunks.append(diff_proc.stdout)

    untracked_proc = _run_git(cwd, ['ls-files', '--others', '--exclude-standard', '--', *real_files])
    if untracked_proc and untracked_proc.returncode == 0:
        for raw_rel in untracked_proc.stdout.splitlines():
            rel = team_policy.normalize_changed_path(raw_rel)
            if not rel:
                continue
            block, line_count = _format_untracked_diff(cwd, rel)
            if block:
                diff_chunks.append(block)
                changed_lines += line_count

    diff_text = '\n'.join(chunk.rstrip('\n') for chunk in diff_chunks if chunk).strip()
    raw_diff_chars = len(diff_text)
    truncated = max_diff_chars > 0 and raw_diff_chars > max_diff_chars
    if truncated:
        diff_text = _clip_text(diff_text, max_diff_chars)

    return {
        'real_code_files': real_files,
        'changed_lines': changed_lines,
        'diff_text': diff_text,
        'head_sha': head_sha,
        'raw_diff_chars': raw_diff_chars,
        'truncated': truncated,
    }


def _parse_writer_entry(entry: Any) -> tuple[Any, Any]:
    if isinstance(entry, dict):
        return entry.get('model', ''), entry.get('host', '')
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        return entry[0], entry[1]
    return entry, ''


def _codex_cli_available() -> bool:
    try:
        return bool(app_server_bridge.resolve_codex_cli())
    except (OSError, app_server_bridge.BridgeError):
        return False


def _claude_target_available(cwd: str) -> bool:
    if not cwd or not claude_launch.resolve_claude():
        return False
    return bool(claude_launch.is_trusted(cwd) or claude_launch.auto_trust_folder(cwd))


def _target_harness(target: dict[str, Any]) -> str:
    return target.get('harness') or ('app' if target.get('host') == 'antigravity' else 'cli')


def _redact_error(err: Any) -> str:
    return app_server_bridge.redact_codex_error(str(err))[:300]


def _is_personal_host_candidate(candidate: dict[str, Any]) -> bool:
    host = candidate.get('host')
    return host in ('claude', 'antigravity') or (
        host == 'codex' and not final_gate._is_aiden_channel_target(candidate)
    )


def select_reviewer_target(
    cwd: str = '',
    *,
    team_cfg: dict[str, Any] | None = None,
    writer_models: Any = (),
    exclude_families: Any = (),
    session_aiden_degraded: bool = False,
    exclude_aiden_models: Any = (),
) -> dict[str, Any] | None:
    """Prefer heterogeneous reviewers and keep company teams on their configured channels."""
    if teams.is_company_only_team(team_cfg):
        if not _codex_cli_available():
            return None
        writer_families = set()
        for entry in writer_models or ():
            model, host = _parse_writer_entry(entry)
            bindings = entry if isinstance(entry, dict) else {}
            writer_families.add(team_policy.model_family(
                model, host, codex_profile=bindings.get('codex_profile') or '',
                model_provider=bindings.get('model_provider') or '',
            ) if model else 'other')
        company_candidates = []
        for target in final_gate._iter_company_role_candidates(
            team_cfg, effort='medium',
            session_aiden_degraded=session_aiden_degraded,
            exclude_aiden_models=exclude_aiden_models,
        ):
            family = team_policy.model_family(
                target['model'], target['host'], codex_profile=target['codex_profile'],
                model_provider=target['model_provider'],
            )
            if family in (exclude_families or ()):
                continue
            target.update(
                reviewer_family=family, writer_families=sorted(writer_families),
                heterogeneous=bool(writer_families) and 'other' not in writer_families
                and family != 'other' and family not in writer_families,
            )
            company_candidates.append(target)
        company_candidates.sort(
            key=lambda target: (not target['heterogeneous'], not final_gate._is_aiden_channel_target(target)),
        )
        if not company_candidates:
            return None
        return dict(company_candidates[0], fallback_targets=company_candidates[1:])

    family_counts: Counter[str] = Counter()
    for entry in writer_models or ():
        model, host = _parse_writer_entry(entry)
        family = team_policy.model_family(model, host)
        if family in ('codex', 'claude', 'gemini'):
            family_counts[family] += 1

    writer_families = sorted(family_counts)
    excluded = {
        str(fam).strip().lower()
        for fam in (exclude_families or ())
        if str(fam or '').strip()
    }
    if {'codex', 'claude', 'gemini'}.issubset(family_counts):
        primary_writer = family_counts.most_common(1)[0][0]
        blocked_families = {primary_writer} | excluded
    else:
        blocked_families = set(writer_families) | excluded

    candidates: list[dict[str, Any]] = []
    if 'codex' not in blocked_families and _codex_cli_available():
        route = team_policy.resolve_abundant_route(
            official_model='gpt-6.2-sol',
            session_degraded=session_aiden_degraded,
            exclude_models=exclude_aiden_models,
        )
        codex_target: dict[str, Any] = {
            'host': 'codex',
            'harness': 'cli',
            'model': route['model'],
            'effort': 'medium',
            'reviewer_family': 'codex',
        }
        if route.get('provider'):
            codex_target['model_provider'] = route['provider']
        if route.get('tier'):
            codex_target['aiden_route_tier'] = route['tier']
        if route.get('fallback_from'):
            codex_target['aiden_fallback_from'] = route['fallback_from']
        candidates.append(codex_target)

    if 'claude' not in blocked_families and _claude_target_available(cwd):
        candidates.append({
            'host': 'claude',
            'harness': 'cli',
            'model': 'sonnet',
            'effort': 'medium',
            'reviewer_family': 'claude',
        })

    if 'gemini' not in blocked_families:
        candidates.append({
            'host': 'antigravity',
            'harness': 'app',
            'model': 'gemini-4-neon-medium',
            'effort': 'medium',
            'reviewer_family': 'gemini',
        })

    candidates = [candidate for candidate in candidates
                  if not (_is_personal_host_candidate(candidate)
                          and team_policy.host_auth_unavailable(candidate.get('host')))]
    if not candidates:
        return None

    from tatai.core.team_orchestrator import host_quota_exhausted
    candidates.sort(key=lambda candidate: bool(
        _is_personal_host_candidate(candidate) and host_quota_exhausted(candidate.get('host'))
    ))

    primary = dict(candidates[0])
    primary['writer_families'] = writer_families
    primary['fallback_targets'] = [
        dict(alt, writer_families=list(writer_families))
        for alt in candidates[1:]
    ]
    return primary


def resolve_async_review_target(
    team_cfg: dict[str, Any] | None,
    cwd: str,
    *,
    writer_models: Any = (),
    exclude_families: Any = (),
    session_aiden_degraded: bool = False,
    exclude_aiden_models: Any = (),
) -> dict[str, Any] | None:
    return select_reviewer_target(
        cwd, team_cfg=team_cfg, writer_models=writer_models, exclude_families=exclude_families,
        session_aiden_degraded=session_aiden_degraded, exclude_aiden_models=exclude_aiden_models,
    )


def build_async_review_prompt(
    snapshot: dict[str, Any], *, user_goal: str = '',
    architect_spec: str = '', check_patch_workarounds: bool = False,
) -> str:
    """Build a strict P0/P1-only background code review prompt from a diff snapshot."""
    files = list((snapshot or {}).get('real_code_files') or ())
    changed_lines = int((snapshot or {}).get('changed_lines') or 0)
    head_sha = str((snapshot or {}).get('head_sha') or '').strip()
    diff_text = str((snapshot or {}).get('diff_text') or '').strip()
    goal_excerpt = _clip_text(user_goal, 1200)

    parts = [
        '请对以下已通过基础测试的代码改动做只读异步高危审查。',
        '仅报告客观、具体的 P0/P1 真实缺陷：',
        '- P0：崩溃/未捕获异常、并发竞态或死锁、数据损坏/丢失、严重安全或权限漏洞。',
        '- P1：明确违反用户目标的核心逻辑错误、状态机/边界条件错误导致功能失效。',
        *([teams.ARCHITECT_ANTI_PATCH_P1_RULE] if check_patch_workarounds else []),
        '严禁报告代码风格、命名偏好、轻微重构建议、假设性担忧或 P2/P3 问题。',
        '如果没有确凿的 P0/P1 缺陷，必须返回 verdict="CLEAN" 且 findings=[]。',
    ]
    if goal_excerpt:
        parts.append(f'\n用户目标：\n{goal_excerpt}')
    if check_patch_workarounds and (spec_excerpt := _clip_text(architect_spec, 1600)):
        parts.append(f'\n本轮施工契约（审查依据）：\n{spec_excerpt}')
    parts.append(f'\n变更文件（{len(files)} 个，约 {changed_lines} 行，HEAD={head_sha or "unknown"}）：')
    parts.append('\n'.join(f'- {path}' for path in files[:40]) or '- (无)')
    parts.append(f'\nDiff：\n```diff\n{diff_text or "(empty diff)"}\n```')
    return '\n'.join(parts)


def normalize_async_review_result(raw: Any) -> dict[str, Any]:
    """Validate and denoise model output, forcing `CLEAN` when no valid P0/P1 findings remain."""
    if not isinstance(raw, dict):
        raise ValueError('异步审查输出格式无效')

    normalized_findings: list[dict[str, str]] = []
    for item in (raw.get('findings') or ()):
        if not isinstance(item, dict):
            continue
        severity = str(item.get('severity') or '').strip().upper()
        reason = _clip_text(item.get('reason'), 800)
        if severity not in ('P0', 'P1') or not reason:
            continue
        title = _clip_text(item.get('title'), 160) or reason[:80]
        normalized_findings.append({
            'severity': severity,
            'file': _clip_text(item.get('file'), 240),
            'title': title,
            'reason': reason,
            'impact': _clip_text(item.get('impact'), 400),
            'fix_hint': _clip_text(item.get('fix_hint'), 400),
        })
        if len(normalized_findings) >= _MAX_FINDINGS:
            break

    summary = _clip_text(raw.get('summary'), 500)
    if not normalized_findings:
        return {
            'verdict': 'CLEAN',
            'summary': summary or '未发现 P0/P1 缺陷',
            'findings': [],
        }

    return {
        'verdict': 'ALERT',
        'summary': summary or f'发现 {len(normalized_findings)} 项 P0/P1 潜在缺陷',
        'findings': normalized_findings,
    }


def build_async_review_fix_prompt(alert_meta: dict[str, Any]) -> str:
    """Format an actionable remediation prompt from an `async_review_alert` metadata payload."""
    findings = (alert_meta or {}).get('findings') or ()
    summary = str((alert_meta or {}).get('summary') or '').strip()
    lines = ['请针对后台代码审查发现的以下 P0/P1 问题进行定向修复并跑相关测试验证：']
    if summary:
        lines.append(f'摘要：{summary}')
    for idx, finding in enumerate(findings, start=1):
        if not isinstance(finding, dict):
            continue
        sev = finding.get('severity') or 'P1'
        file_path = finding.get('file') or '(未知文件)'
        title = finding.get('title') or ''
        reason = finding.get('reason') or ''
        impact = finding.get('impact') or ''
        fix_hint = finding.get('fix_hint') or ''
        header = f'{idx}. [{sev}] {file_path}' + (f' - {title}' if title else '')
        lines.append(header)
        if reason:
            lines.append(f'   原因：{reason}')
        if impact:
            lines.append(f'   影响：{impact}')
        if fix_hint:
            lines.append(f'   修复建议：{fix_hint}')
    return '\n'.join(lines)


def _is_job_current(root_session_id: str, job_id: str, stop_event: threading.Event) -> bool:
    if stop_event.is_set():
        return False
    with _jobs_lock:
        current = _active_jobs.get(root_session_id)
        return bool(current and current.get('job_id') == job_id)


def _bump_board_seq(board: Any) -> None:
    if board is not None and hasattr(board, 'bump_event_seq'):
        try:
            board.bump_event_seq()
        except Exception:
            pass


def cancel_async_review(root_session_id: str, *, reason: str = 'superseded') -> bool:
    """Cancel any active background code review for `root_session_id` without holding session locks."""
    with _jobs_lock:
        entry = _active_jobs.pop(root_session_id, None)
    if entry is None:
        try:
            persisted = ((teams.get_team_session(root_session_id) or {}).get('state') or {}).get('async_review_state')
            if isinstance(persisted, dict) and persisted.get('status') in {'running', 'queued', 'pending', 'error', 'failed'}:
                teams.update_team_state(
                    root_session_id,
                    async_review_state={
                        **persisted,
                        'status': 'cancelled',
                        'cancel_reason': reason,
                        'updated_at': time.time(),
                    },
                )
        except Exception:
            pass
        return False
    entry['stop_event'].set()
    concurrency.notify_all()
    with entry['emit_lock']:
        if entry.get('completed'):
            return False
        try:
            teams.update_team_state(
                root_session_id,
                async_review_state={
                    'job_id': entry['job_id'],
                    **({'turn_seq': entry['turn_seq']} if entry.get('turn_seq') else {}),
                    'status': 'cancelled',
                    'cancel_reason': reason,
                    'updated_at': time.time(),
                },
            )
        except Exception:
            pass
    return True


def is_async_review_active(root_session_id: str) -> bool:
    """Return True while a non-cancelled background code review thread is still running."""
    with _jobs_lock:
        entry = _active_jobs.get(root_session_id)
        if not entry:
            return False
        thread = entry.get('thread')
        return bool(not entry['stop_event'].is_set() and thread is not None and thread.is_alive())


def schedule_async_code_review(
    board: Any,
    root_session_id: str,
    *,
    team_cfg: dict[str, Any] | None = None,
    cwd: str,
    snapshot: dict[str, Any],
    user_goal: str,
    writer_models: Any,
    trigger_reason: str,
    turn_seq: int = 0,
    runner: Callable[..., dict[str, Any]] | None = None,
    session_aiden_degraded: bool = False,
    exclude_aiden_models: Any = (),
    architect_spec: str = '',
    check_patch_workarounds: bool = False,
) -> str | None:
    """Schedule a non-blocking heterogeneous background code review for `root_session_id`."""
    cancel_async_review(root_session_id, reason='superseded')

    company_only = teams.is_company_only_team(team_cfg)
    target = resolve_async_review_target(
        team_cfg,
        cwd,
        writer_models=writer_models,
        session_aiden_degraded=session_aiden_degraded,
        exclude_aiden_models=exclude_aiden_models,
    )
    if target is None:
        try:
            teams.update_team_state(
                root_session_id,
                async_review_state={
                    'status': 'skipped_no_company_channel' if company_only else 'skipped_no_heterogeneous_host',
                    'trigger_reason': trigger_reason,
                    'turn_seq': turn_seq,
                    'updated_at': time.time(),
                },
            )
        except Exception:
            pass
        return None

    job_id = 'acr_' + uuid.uuid4().hex[:12]
    stop_event = threading.Event()
    emit_lock = threading.Lock()
    checked_files = list((snapshot or {}).get('real_code_files') or ())
    changed_lines = int((snapshot or {}).get('changed_lines') or 0)
    started_at = time.time()

    initial_target = target
    attempts: list[dict[str, Any]] = []

    def _observations(current: dict[str, Any], fallback_used: bool) -> dict[str, Any]:
        return {
            'reviewer_harness': _target_harness(current),
            'initial_reviewer_host': initial_target.get('host'),
            'initial_reviewer_model': initial_target.get('model'),
            'initial_reviewer_harness': _target_harness(initial_target),
            'initial_reviewer_family': initial_target.get('reviewer_family'),
            'fallback_used': fallback_used,
            'attempts': list(attempts),
            'started_at': started_at,
        }

    def _log_result(current: dict[str, Any], fallback_used: bool, status: str, duration_ms: int) -> None:
        log = _LOG.warning if status == 'error' else _LOG.info
        log('async review job_id=%s status=%s initial=%s/%s/%s actual=%s/%s/%s '
            'fallback_used=%s attempts=%s duration_ms=%s error=%s',
            job_id, status, _redact_error(initial_target.get('host')),
            _redact_error(initial_target.get('model')), _redact_error(_target_harness(initial_target)),
            _redact_error(current.get('host')), _redact_error(current.get('model')),
            _redact_error(_target_harness(current)), fallback_used, len(attempts), duration_ms,
            attempts[-1].get('error', '') if status == 'error' and attempts else '')

    try:
        teams.update_team_state(
            root_session_id,
            async_review_state={
                'job_id': job_id,
                'status': 'running',
                **_observations(target, False),
                'trigger_reason': trigger_reason,
                'turn_seq': turn_seq,
                'reviewer_host': target.get('host'),
                'reviewer_model': target.get('model'),
                'reviewer_family': target.get('reviewer_family'),
                **({'heterogeneous': target.get('heterogeneous', False)} if company_only else {}),
                'writer_families': list(target.get('writer_families') or ()),
                'checked_files': checked_files,
                'changed_lines': changed_lines,
                'started_at': started_at,
                'updated_at': started_at,
            },
        )
    except Exception:
        pass

    def _worker() -> None:
        started_mono = time.monotonic()
        review_options = (
            {'architect_spec': architect_spec, 'check_patch_workarounds': True} if check_patch_workarounds else {}
        )
        prompt = build_async_review_prompt(snapshot, user_goal=user_goal, **review_options)
        candidates = [target, *(target.get('fallback_targets') or ())]
        normalized: dict[str, Any] | None = None
        used_target = target
        last_error = ''
        fallback_used = False

        def _record_attempt(status: str, attempt_start: float, error: str = '') -> None:
            record = {
                'host': candidate.get('host'), 'harness': _target_harness(candidate),
                'model': candidate.get('model'), 'family': candidate.get('reviewer_family'),
                'status': status, 'duration_ms': round((time.monotonic() - attempt_start) * 1000),
            }
            if error:
                record['error'] = error
            attempts.append(record)
            if status != 'ok':
                _LOG.warning('async review candidate failed job_id=%s host=%s model=%s harness=%s '
                             'status=%s fallback_used=%s attempts=%s duration_ms=%s error=%s',
                             job_id, _redact_error(record['host']), _redact_error(record['model']),
                             _redact_error(record['harness']), status, fallback_used, len(attempts),
                             record['duration_ms'], error)

        try:
            for idx, candidate in enumerate(candidates):
                if not _is_job_current(root_session_id, job_id, stop_event):
                    return
                used_target = candidate
                fallback_used = idx > 0
                attempt_start = time.monotonic()
                if fallback_used:
                    _LOG.warning('async review fallback job_id=%s host=%s model=%s harness=%s attempts=%s',
                                 job_id, _redact_error(candidate.get('host')),
                                 _redact_error(candidate.get('model')), _redact_error(_target_harness(candidate)),
                                 len(attempts))
                    with emit_lock:
                        if not _is_job_current(root_session_id, job_id, stop_event):
                            return
                        teams.update_team_state(root_session_id, async_review_state={
                            'job_id': job_id, 'status': 'running', 'trigger_reason': trigger_reason,
                            'turn_seq': turn_seq, 'reviewer_host': candidate.get('host'),
                            'reviewer_model': candidate.get('model'),
                            'reviewer_family': candidate.get('reviewer_family'),
                            **({'heterogeneous': candidate.get('heterogeneous', False)} if company_only else {}),
                            'writer_families': list(candidate.get('writer_families') or ()),
                            'checked_files': checked_files, 'changed_lines': changed_lines,
                            **_observations(candidate, True), 'updated_at': time.time(),
                        })
                if company_only:
                    try:
                        final_gate._validate_company_review_target(candidate, team_cfg)
                    except (RuntimeError, app_server_bridge.BridgeError, OSError, ValueError) as exc:
                        last_error = _redact_error(exc)
                        _record_attempt('skipped', attempt_start, last_error)
                        continue
                try:
                    if callable(runner):
                        raw = runner(
                            candidate,
                            cwd,
                            prompt,
                            output_schema=ASYNC_REVIEW_OUTPUT_SCHEMA,
                            timeout=ASYNC_REVIEW_TIMEOUT,
                            stop_event=stop_event,
                        )
                    else:
                        raw = final_gate.run_readonly_structured_call(
                            candidate,
                            cwd,
                            prompt,
                            output_schema=ASYNC_REVIEW_OUTPUT_SCHEMA,
                            app_title=ASYNC_REVIEW_APP_TITLE,
                            app_preamble=ASYNC_REVIEW_APP_PREAMBLE,
                            timeout=ASYNC_REVIEW_TIMEOUT,
                            stop_event=stop_event,
                            lane=concurrency.LANE_WORKER,
                            **({'team_cfg': team_cfg} if company_only else {}),
                        )
                    normalized = normalize_async_review_result(raw)
                    _record_attempt('ok', attempt_start)
                    if used_target.get('model_provider') == app_server_bridge.AIDEN_GW_PROVIDER:
                        app_server_bridge.record_aiden_recovery(
                            channel='aiden_codex', model=used_target.get('model'), reason='success',
                        )
                    break
                except InterruptedError:
                    return
                except Exception as exc:
                    detail = '\n'.join(str(value) for value in (
                        exc, getattr(exc, 'stderr_tail', ''), getattr(exc, 'stdout_tail', ''),
                    ) if value)
                    if not company_only and _is_personal_host_candidate(candidate):
                        if team_policy.is_host_auth_unavailable_error(detail):
                            team_policy.mark_host_auth_unavailable(candidate.get('host'), detail)
                        from tatai.core.team_orchestrator import is_quota_exhausted_error, mark_host_quota_exhausted
                        if is_quota_exhausted_error(detail):
                            mark_host_quota_exhausted(candidate.get('host'), detail)
                    last_error = _redact_error(detail)
                    is_timeout = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
                    _record_attempt('timeout' if is_timeout else 'error', attempt_start, last_error)
                    final_gate._mark_aiden_company_exhausted(
                        candidate,
                        last_error,
                        force=is_timeout,
                        is_timeout=is_timeout,
                    )

            duration_ms = round((time.monotonic() - started_mono) * 1000)
            with emit_lock:
                if not _is_job_current(root_session_id, job_id, stop_event):
                    return
                with _jobs_lock:
                    current = _active_jobs.get(root_session_id)
                    if not current or current.get('job_id') != job_id:
                        return
                    current['completed'] = True
                    _active_jobs.pop(root_session_id, None)

                _log_result(used_target, fallback_used,
                            'error' if normalized is None else normalized['verdict'].lower(), duration_ms)
                if normalized is None:
                    teams.update_team_state(
                        root_session_id,
                        async_review_state={
                            'job_id': job_id,
                            'status': 'error',
                            'trigger_reason': trigger_reason,
                            'turn_seq': turn_seq,
                            **_observations(used_target, fallback_used),
                            'reviewer_host': used_target.get('host'),
                            'reviewer_model': used_target.get('model'),
                            'reviewer_family': used_target.get('reviewer_family'),
                            **({'heterogeneous': used_target.get('heterogeneous', False)} if company_only else {}),
                            'writer_families': list(used_target.get('writer_families') or ()),
                            'checked_files': checked_files,
                            'changed_lines': changed_lines,
                            'duration_ms': duration_ms,
                            'error': last_error or 'async review failed',
                            'updated_at': time.time(),
                        },
                    )
                    return

                if normalized['verdict'] == 'CLEAN':
                    teams.update_team_state(
                        root_session_id,
                        async_review_state={
                            'job_id': job_id,
                            'status': 'clean',
                            'verdict': 'CLEAN',
                            'summary': normalized['summary'],
                            'trigger_reason': trigger_reason,
                            'turn_seq': turn_seq,
                            **_observations(used_target, fallback_used),
                            'reviewer_host': used_target.get('host'),
                            'reviewer_model': used_target.get('model'),
                            'reviewer_family': used_target.get('reviewer_family'),
                            **({'heterogeneous': used_target.get('heterogeneous', False)} if company_only else {}),
                            'writer_families': list(used_target.get('writer_families') or ()),
                            'checked_files': checked_files,
                            'changed_lines': changed_lines,
                            'duration_ms': duration_ms,
                            'updated_at': time.time(),
                        },
                    )
                    if resolve_covered_async_review_alerts(
                            root_session_id, checked_files,
                            resolved_by='async_review_clean', cwd=cwd):
                        _bump_board_seq(board)
                    return

                max_sev = (
                    'P0'
                    if any(item.get('severity') == 'P0' for item in normalized['findings'])
                    else 'P1'
                )
                alert_meta = {
                    **_observations(used_target, fallback_used),
                    'kind': 'async_review_alert',
                    'alert_id': job_id,
                    'head_sha': str((snapshot or {}).get('head_sha') or '').strip(),
                    'status': 'open',
                    'severity': max_sev,
                    'reviewer_model': used_target.get('model'),
                    'reviewer_host': used_target.get('host'),
                    'reviewer_family': used_target.get('reviewer_family'),
                    **({'heterogeneous': used_target.get('heterogeneous', False)} if company_only else {}),
                    'writer_families': list(used_target.get('writer_families') or ()),
                    'trigger_reason': trigger_reason,
                    'checked_files': checked_files,
                    'changed_lines': changed_lines,
                    'summary': normalized['summary'],
                    'findings': normalized['findings'],
                    'duration_ms': duration_ms,
                    'turn_seq': turn_seq,
                }
                teams.append_ledger_entry(
                    root_session_id,
                    'system',
                    normalized['summary'],
                    meta=alert_meta,
                )
                teams.update_team_state(
                    root_session_id,
                    async_review_state={
                        **alert_meta,
                        'job_id': job_id,
                        'status': 'alert',
                        'verdict': 'ALERT',
                        'blocking_alert': True,
                        'blocking_review_id': job_id,
                        'blocking_summary': normalized['summary'],
                        'blocking_turn_seq': turn_seq,
                        'updated_at': time.time(),
                    },
                )
                _bump_board_seq(board)
        except Exception:
            pass
        finally:
            with _jobs_lock:
                current = _active_jobs.get(root_session_id)
                if current and current.get('job_id') == job_id:
                    _active_jobs.pop(root_session_id, None)

    thread = threading.Thread(
        target=_worker,
        name=f'async-code-review-{job_id}',
        daemon=True,
    )
    with _jobs_lock:
        _active_jobs[root_session_id] = {
            'job_id': job_id,
            'turn_seq': turn_seq,
            'stop_event': stop_event,
            'emit_lock': emit_lock,
            'thread': thread,
        }
    thread.start()
    return job_id
