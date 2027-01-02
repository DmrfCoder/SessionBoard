"""Canonical team routing, risk classification, and deterministic auto-chain policy kernel."""
from __future__ import annotations

import os
import re
import tempfile
import threading
import time
from typing import Any, Callable

import app_server_bridge
from tatai.core import teams

DOC_FILE_EXTENSIONS = ('.md', '.markdown', '.txt', '.rst', '.adoc', '.mdx')
STYLE_FILE_EXTENSIONS = ('.css', '.scss', '.less')
ASSET_EXTRA_EXTENSIONS = ('.svg',)
IMAGE_ARTIFACT_EXTENSIONS = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.bmp', '.svg')
ABUNDANT_POOL_PROVIDERS = tuple(getattr(app_server_bridge, 'ABUNDANT_POOL_PROVIDERS', ('aiden_gw',)))
B_TIER_GATE_BYPASS_MAX_FILES = 10
B_TIER_GATE_BYPASS_MAX_LINES = 500
FRONTLINE_SMALL_FIX_MAX_FILES = 3
ASYNC_REVIEW_MIN_FILES = 4
ASYNC_REVIEW_MIN_LINES = 150

LEGACY_TIERED_RESEARCH_ROUTE = {
    'mode': 'custom',
    'host': 'antigravity',
    'harness': 'auto',
    'model': 'gemini-4-neon-medium',
    'effort': 'medium',
}

HIGH_RISK_PATH_RE = re.compile(
    r'(?<![a-z0-9])(?:'
    r'auth(?:entication|orization)?|oauth2?|sso|login|tokens?|jwt|permissions?|rbac|acl|polic(?:y|ies)|'
    r'security|crypto|secrets?|credentials?|sandbox|hook[-_]bridge|'
    r'pay|payments?|billing|checkout|wallets?|refunds?|invoices?|pricing|subscriptions?|orders?|'
    r'team[-_]orchestrator|final[-_]gate|guards?|state[-_]machine|migrations?|schemas?|'
    r'install[-_]app|build[-_]release|deploy(?:ment)?s?|releases?|rollbacks?|dockerfile|'
    r'docker[-_]compose|k8s|helm|terraform'
    r')(?![a-z0-9])'
)
HIGH_RISK_DIRECTORY_RE = re.compile(r'(?:^|/)\.github/workflows(?:/|$)')

# Paths where even a tiny diff must not bypass every independent check (auth, permissions, payments, secrets,
# state machines, schema migrations, deploy/CI). Matched on path tokens so `author.py` does not hit `auth`.
SENSITIVE_PATH_RE = re.compile(
    r'(?:^|[^a-z0-9])(?:'
    r'auth|authn|authz|oauth|sso|login|logout|signin|signup|passwords?|credentials?|secrets?|tokens?|jwt|'
    r'permissions?|acl|rbac|privileges?|policy|policies|security|crypto|encrypt\w*|'
    r'payments?|billing|checkout|invoices?|refunds?|wallets?|subscriptions?|pricing|orders?|'
    r'state_?machines?|fsm|migrations?|deploy\w*|\.github|workflows?|dockerfile|k8s|helm|terraform'
    r')(?:$|[^a-z0-9])'
)

_DELETION_SUFFIX = ' (已删除/还原)'
_TEST_FILE_NAME = re.compile(r'^test_.*\.py$|(?:_test|\.test|\.spec)\.')
_LOW_RISK_TEST_NAME_RE = re.compile(
    r'^(?:test_.*\.py|.+_test\.(?:py|go|rs)|.+\.(?:test|spec)\.[^.]+)$',
    re.I,
)
_LOW_RISK_TEST_CASE_SUFFIXES = ('Test.java', 'Test.kt', 'Tests.swift')

_ABUNDANT_BARE_MODEL_PREFIXES = ('team-gpt-', 'doubao-', 'ark-', 'dycoder', 'aiu-')
_CODEX_OFFICIAL_MODEL_PREFIXES = ('gpt-', 'o1', 'o3', 'o4', 'codex-')
_CODEX_FAMILY_MODEL_PREFIXES = ('gpt-', 'team-gpt-', 'aiu-gpt-', 'codex-', 'o1', 'o3', 'o4')
_CLAUDE_FAMILY_MODEL_PREFIXES = ('opus', 'sonnet', 'haiku')
_NON_CODE_ACTION_MODES = frozenset({'review', 'research', 'ops', 'plan'})
_DEFAULT_REVIEWER_IDS = ('2-2', 'code-reviewer', 'reviewer', '3-1')


_HOST_AUTH_LOCK = threading.Lock()
_HOST_AUTH_UNAVAILABLE: dict[str, float] = {}
_HOST_AUTH_ERROR = re.compile(
    r'(?<![a-z0-9_])(?:not logged in|please run /login|authentication_error|'
    r'not authenticated|login required|invalid api key)(?![a-z0-9_])', re.I,
)


def is_host_auth_unavailable_error(detail: Any) -> bool:
    """Recognize explicit authentication failures, not transient transport errors."""
    return bool(_HOST_AUTH_ERROR.search(str(detail or '')))


def mark_host_auth_unavailable(host: str, detail: str = '', *,
                               cooldown_seconds: float = 1800.0,
                               now: float | None = None) -> float:
    """Record a bounded host cooldown; never retain credentials or error text."""
    key = str(host or '').strip().lower()
    current = time.monotonic() if now is None else now
    deadline = current + max(0.0, min(float(cooldown_seconds), 1800.0))
    if key:
        with _HOST_AUTH_LOCK:
            _HOST_AUTH_UNAVAILABLE[key] = deadline
    return deadline


def host_auth_unavailable(host: str, *, now: float | None = None) -> bool:
    key = str(host or '').strip().lower()
    current = time.monotonic() if now is None else now
    with _HOST_AUTH_LOCK:
        deadline = _HOST_AUTH_UNAVAILABLE.get(key)
        if deadline is None:
            return False
        if current >= deadline:
            _HOST_AUTH_UNAVAILABLE.pop(key, None)
            return False
        return True


def clear_host_auth_unavailable(host: str | None = None) -> None:
    with _HOST_AUTH_LOCK:
        if host is None:
            _HOST_AUTH_UNAVAILABLE.clear()
        else:
            _HOST_AUTH_UNAVAILABLE.pop(str(host).strip().lower(), None)


def model_family(model: Any, host: Any = '', *, codex_profile: str = '', model_provider: str = '') -> str:
    """Classify known models and keep virtual routes or custom defaults unknown."""
    m = str(model or '').strip().lower()
    h = str(host or '').strip().lower()
    if '/' in m:
        m = m.rsplit('/', 1)[-1].strip()
    if m == 'auto' or m.startswith('ark-'):
        return 'other'
    if m.startswith(('doubao', 'seed')):
        return 'doubao'
    for family in ('deepseek', 'glm', 'kimi'):
        if m.startswith(family):
            return family
    if 'gemini' in m or 'neon' in m:
        return 'gemini'
    if 'claude' in m or m.startswith(_CLAUDE_FAMILY_MODEL_PREFIXES):
        return 'claude'
    if m.startswith(_CODEX_FAMILY_MODEL_PREFIXES):
        return 'codex'
    if m or codex_profile or model_provider not in ('', None, 'openai'):
        return 'other'
    if h == 'antigravity':
        return 'gemini'
    if h == 'codex':
        return 'codex'
    if h == 'claude':
        return 'claude'
    return 'other'


def is_heterogeneous_pair(
    writer_model: Any, writer_host: Any, reviewer_model: Any, reviewer_host: Any, *,
    writer_codex_profile: str = '', writer_model_provider: str = '',
    reviewer_codex_profile: str = '', reviewer_model_provider: str = '',
) -> bool:
    """Return True iff writer and reviewer resolve to distinct known model families."""
    wf = model_family(writer_model, writer_host, codex_profile=writer_codex_profile, model_provider=writer_model_provider)
    rf = model_family(reviewer_model, reviewer_host, codex_profile=reviewer_codex_profile, model_provider=reviewer_model_provider)
    return wf != 'other' and rf != 'other' and wf != rf


def can_bypass_b_tier_final_gate(
    *,
    changed_files: Any,
    changed_file_count: int | None,
    changed_lines: int | None,
    has_independent_review: bool,
    has_heterogeneous_review: bool,
    has_passing_verification: bool,
    unmet_required_count: int = 0,
    explicit_closing_request: bool = False,
    commit_requested_uncommitted: bool = False,
) -> tuple[bool, str]:
    """Allow B-tier delivery to skip the external final gate when independently reviewed by another model family."""
    if (
        not isinstance(changed_file_count, int)
        or isinstance(changed_file_count, bool)
        or not (0 < changed_file_count <= B_TIER_GATE_BYPASS_MAX_FILES)
    ):
        return (False, '')
    if (
        not isinstance(changed_lines, int)
        or isinstance(changed_lines, bool)
        or not (0 <= changed_lines <= B_TIER_GATE_BYPASS_MAX_LINES)
    ):
        return (False, '')
    if not changed_files:
        return (False, '')
    if has_high_risk_changed_files(changed_files) or has_sensitive_changes(changed_files):
        return (False, '')
    if unmet_required_count != 0 or explicit_closing_request or commit_requested_uncommitted:
        return (False, '')
    if not (has_independent_review and has_heterogeneous_review and has_passing_verification):
        return (False, '')
    return (True, 'fast_track_b_tier_verified')


def normalize_changed_path(path: Any) -> str:
    """Normalize a changed path without ever stripping dot-directories like `.github`."""
    if path is None:
        return ''
    cleaned = str(path).strip().removesuffix(_DELETION_SUFFIX).strip().replace('\\', '/')
    return re.sub(r'^(?:\./)+', '', cleaned)



def is_ephemeral_temp_path(path: Any) -> bool:
    """Exclude disposable artifacts using directory boundaries, not filename tokens."""
    norm = normalize_changed_path(path)
    if not norm or '\0' in norm:
        return False
    norm = os.path.normpath(norm).replace('\\', '/')
    if {'doc-fetch-resources', '.ui-audit'}.intersection(norm.lower().split('/')):
        return True
    if not os.path.isabs(norm):
        return False
    roots = ['/tmp', '/private/tmp', '/var/tmp', '/private/var/tmp',
             '/var/folders', '/private/var/folders', '/dev/shm']
    try:
        roots.append(tempfile.gettempdir())
    except OSError:
        pass
    candidates = [norm]
    try:
        candidates.append(os.path.realpath(norm))
    except OSError:
        pass
    for root in list(roots):
        try:
            roots.append(os.path.realpath(root))
        except OSError:
            pass
    return any(candidate == root.rstrip('/') or candidate.startswith(root.rstrip('/') + '/')
               for candidate in candidates for root in roots)


def is_doc_or_test_path(path: Any) -> bool:
    """Return True if the normalized path is documentation or a unit-test file/directory."""
    norm = normalize_changed_path(path)
    if not norm or norm.endswith('/'):
        return False
    lower = norm.lower()
    parts = lower.split('/')
    lower_name = parts[-1]
    orig_name = norm.rsplit('/', 1)[-1]
    if lower_name.endswith(DOC_FILE_EXTENSIONS):
        return True
    if 'tests' in parts[:-1] or '__tests__' in parts[:-1]:
        return True
    if _TEST_FILE_NAME.search(lower_name) or _LOW_RISK_TEST_NAME_RE.match(orig_name):
        return True
    return any(
        orig_name.endswith(suffix) and len(orig_name) > len(suffix)
        for suffix in _LOW_RISK_TEST_CASE_SUFFIXES
    )


def is_pure_doc_changes(changed_files: Any) -> bool:
    """Return True only when `changed_files` is non-empty and all entries are documentation files."""
    paths = [normalize_changed_path(p).lower() for p in (changed_files or ()) if normalize_changed_path(p)]
    return bool(paths) and all(path.endswith(DOC_FILE_EXTENSIONS) for path in paths)


def is_high_risk_path(path: Any) -> bool:
    """Identify production paths that require independent review/gate even for small edits."""
    norm = normalize_changed_path(path)
    if not norm or is_doc_or_test_path(norm):
        return False
    # Match whole words, including camel case, so payload.py does not match pay.
    words = re.sub(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', '_', norm).lower()
    return bool(HIGH_RISK_PATH_RE.search(words) or HIGH_RISK_DIRECTORY_RE.search(norm.lower()))


def has_high_risk_changed_files(changed_files: Any) -> bool:
    """Return True if any entry in `changed_files` is a high-risk path."""
    return any(is_high_risk_path(path) for path in (changed_files or ()))


def has_sensitive_changes(changed_files: Any) -> bool:
    """Whether any changed path touches auth/permission/payment/secret/state-machine/migration/deploy code."""
    for raw_path in changed_files or ():
        path = normalize_changed_path(raw_path)
        if not path or is_doc_or_test_path(path):
            continue
        # Split camelCase so `AuthService.kt` / `paymentApi.ts` match like `auth_service` / `payment_api`.
        norm = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', path).lower()
        if norm and SENSITIVE_PATH_RE.search(norm):
            return True
    return False


def is_low_risk_asset_path(path: Any, *, allow_svg_and_readme: bool = False) -> bool:
    """Return True only for a non-high-risk, non-sensitive doc, stylesheet, static locale, or unit-test file."""
    norm = normalize_changed_path(path)
    if not norm or norm.endswith('/'):
        return False
    lower = norm.lower()
    parts = lower.split('/')
    orig_name = norm.rsplit('/', 1)[-1]
    lower_name = parts[-1]
    in_test_dir = 'tests' in parts[:-1] or '__tests__' in parts[:-1]
    is_readme_or_changelog = allow_svg_and_readme and lower_name.startswith(('readme', 'changelog'))

    if allow_svg_and_readme and '.' not in orig_name and not in_test_dir and not is_readme_or_changelog:
        return False
    if HIGH_RISK_DIRECTORY_RE.search(lower) or is_high_risk_path(norm) or has_sensitive_changes([norm]):
        return False
    if in_test_dir:
        return True
    if is_readme_or_changelog and '.' not in orig_name:
        return True
    if lower_name.endswith(DOC_FILE_EXTENSIONS) or lower_name.endswith(STYLE_FILE_EXTENSIONS):
        return True
    if allow_svg_and_readme and lower_name.endswith(ASSET_EXTRA_EXTENSIONS):
        return True
    if 'i18n' in parts[:-1] or 'locales' in parts[:-1]:
        return True
    if _LOW_RISK_TEST_NAME_RE.match(orig_name):
        return True
    return any(
        orig_name.endswith(suffix) and len(orig_name) > len(suffix)
        for suffix in _LOW_RISK_TEST_CASE_SUFFIXES
    )


def is_pure_low_risk_asset_changes(changed_files: Any, *, allow_svg_and_readme: bool = False) -> bool:
    """Return True only when `changed_files` is non-empty and every entry is a pure low-risk asset."""
    paths = [normalize_changed_path(p) for p in (changed_files or ()) if normalize_changed_path(p)]
    return bool(paths) and all(
        is_low_risk_asset_path(path, allow_svg_and_readme=allow_svg_and_readme)
        for path in paths
    )


_REVIEW_NEGATION_RE = re.compile(
    r'(?:不要|不用|不需要|不必|无需|别|跳过|免于|免去|取消|skip|no|without)\s*'
    r'(?:再|做|执行|进行|跑|触发|走)?\s*(?:独立)?\s*(?:代码)?(?:审查|code\s*review|review)'
    r'|免审|跳过审查',
    re.IGNORECASE,
)
_EXPLICIT_CODE_REVIEW_RE = re.compile(
    r'(?:做|执行|进行|跑|来|安排)?(?:一下|下|一次|一轮|个)?\s*(?:独立)?代码审查'
    r'|\bcode\s*review\b'
    r'|(?:独立)?审查(?:一下|下|一轮)?\s*(?:这[个次波份]|本次|当前)?\s*(?:代码|改动|变更|diff|pr)'
    r'|(?:帮我|请|麻烦|给我)?\s*review\s*(?:一下|下|一轮)?\s*(?:这[个次波份]|本次|当前)?\s*(?:代码|改动|变更|diff|pr)'
    r'|(?:代码|改动|变更|diff|pr)\s*(?:做|进行)?\s*(?:一下|下)?\s*(?:独立)?(?:审查|review)',
    re.IGNORECASE,
)


def user_explicitly_requested_code_review(text: Any) -> bool:
    """Return True only when the user explicitly requests a code review (excluding negations and plan reviews)."""
    if not isinstance(text, str) or not text.strip():
        return False
    if _REVIEW_NEGATION_RE.search(text):
        return False
    return bool(_EXPLICIT_CODE_REVIEW_RE.search(text))


def is_non_code_for_async_review(path: Any) -> bool:
    """Return True for docs, tests, styles, static locales, images, and `.ui-audit/` artifacts unless high-risk/sensitive."""
    norm = normalize_changed_path(path)
    if not norm or norm.endswith('/'):
        return False
    lower = norm.lower()
    parts = lower.split('/')
    lower_name = parts[-1]
    if HIGH_RISK_DIRECTORY_RE.search(lower) or is_high_risk_path(norm) or has_sensitive_changes([norm]):
        return False
    if is_low_risk_asset_path(norm, allow_svg_and_readme=True):
        return True
    if lower_name.endswith(IMAGE_ARTIFACT_EXTENSIONS):
        return True
    return '.ui-audit' in parts[:-1]


def real_code_files_for_async_review(changed_files: Any) -> list[str]:
    """Return deduplicated normalized paths representing real code changes for async review."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in changed_files or ():
        norm = normalize_changed_path(raw)
        if not norm or norm.endswith('/') or norm in seen or is_ephemeral_temp_path(norm):
            continue
        if not is_non_code_for_async_review(norm):
            seen.add(norm)
            out.append(norm)
    return out


def extract_code_subsystems(paths) -> set[str]:
    """Count independent production-code roots, not root files or low-risk assets."""
    containers = {'packages', 'apps', 'services', 'modules', 'crates'}
    subsystems = set()
    for path in real_code_files_for_async_review(paths):
        parts = path.lower().split('/')
        if len(parts) >= 2:
            subsystems.add('/'.join(parts[:2]) if parts[0] in containers and len(parts) >= 3 else parts[0])
    return subsystems


def should_auto_escalate_frontline_step(
    *,
    has_spec=False,
    design_confirm_requested=False,
    mutating_delegations=(),
    prior_written_files=(),
    direct_written_files=(),
    gate_rejects=0,
    is_independent_entry: bool = False,
    consecutive_verify_failures: int = 0,
) -> tuple[bool, str, str]:
    """Decide from structured signals and objective planned/actual repository changes."""
    if has_spec:
        return (True, 'frontline_spec_authored', '一线已提交施工蓝图，由架构总控重新定方案。')
    if design_confirm_requested:
        return (True, 'frontline_design_confirm', '一线发起方案确认，由架构总控接手。')

    code_delegations = [d for d in mutating_delegations if d.get('action_mode') != 'ops']
    if is_independent_entry:
        return _independent_entry_escalation(
            code_delegations, prior_written_files, direct_written_files, consecutive_verify_failures)
    direct_paths = tuple(direct_written_files or ())
    direct_real = real_code_files_for_async_review(direct_paths)
    if not code_delegations and not direct_real:
        return (False, '', '')
    scopes = [d.get('scope_paths') or () for d in code_delegations]
    prior_paths = tuple(prior_written_files or ())
    prior_real = real_code_files_for_async_review(prior_paths)
    if code_delegations and not direct_real and not prior_real and all(
        is_pure_low_risk_asset_changes(scope, allow_svg_and_readme=True) for scope in scopes
    ):
        return (False, '', '')

    if gate_rejects >= 1:
        return (True, 'frontline_post_gate_reject_rework', '验收门禁打回后再次编码，由架构总控负责返修。')
    if len(code_delegations) >= 2:
        return (True, 'frontline_multi_slice_code', '本波有多路编码委派，超出一线局部小修边界。')

    scope = scopes[0] if scopes else ()
    real_files = set(prior_real).union(direct_real, real_code_files_for_async_review(scope))
    if len(real_files) > FRONTLINE_SMALL_FIX_MAX_FILES:
        return (True, 'frontline_scope_exceeds_small_fix',
                f'本轮累计与拟改源码共 {len(real_files)} 个文件，超出一线小修上限 {FRONTLINE_SMALL_FIX_MAX_FILES}。')
    if len(extract_code_subsystems(real_files)) >= 2:
        return (True, 'frontline_cross_subsystem_code', '源码改动跨多个独立子系统，由架构总控统筹。')

    all_paths = (*prior_paths, *direct_paths, *scope)
    if has_high_risk_changed_files(all_paths) or has_sensitive_changes(all_paths):
        delegation = code_delegations[0] if code_delegations else {}
        direct_high_risk = has_high_risk_changed_files(direct_paths) or has_sensitive_changes(direct_paths)
        if not direct_high_risk and (teams.base_role_id(delegation.get('role_id')) in {'2-1', 'coder'}
                                    or delegation.get('role_level') == '2-1'):
            return (True, 'frontline_senior_high_risk_code', '主力研发编码涉及高敏路径，由架构总控定方案。')
        return (True, 'frontline_high_risk_code', '一线直接写入或拟派编码涉及高敏路径，由架构总控定方案。')
    return (False, '', '')


def _independent_entry_escalation(code_delegations, prior_paths, direct_paths, failures):
    all_paths = [*(prior_paths or ()), *(direct_paths or ())]
    for delegation in code_delegations:
        all_paths.extend(delegation.get('scope_paths') or ())
    real_files = set(real_code_files_for_async_review(all_paths))
    if failures >= 2:
        return True, 'independent_repeated_verify_failure', '连续两次验收失败，由高级主控接手。'
    if len(code_delegations) >= 2:
        return True, 'frontline_multi_slice_code', '本波多路编码委派，由高级主控统筹。'
    if len(real_files) >= 5:
        return True, 'frontline_scope_exceeds_small_fix', '累计生产源码达到五个文件，由高级主控统筹。'
    if len(extract_code_subsystems(real_files)) >= 3:
        return True, 'frontline_cross_subsystem_code', '源码跨三个子系统，由高级主控统筹。'
    if has_high_risk_changed_files(all_paths) or has_sensitive_changes(all_paths):
        return True, 'frontline_high_risk_code', '改动涉及高危或高敏路径，由高级主控定方案。'
    return False, '', ''


def should_trigger_async_code_review(
    *,
    changed_files: Any,
    changed_lines: int | None,
    tests_passed: bool,
    has_failure_signal: bool = False,
    sync_review_already_ran: bool = False,
    turn_read_only: bool = False,
    force_deferred: bool = False,
) -> tuple[bool, str]:
    """Decide whether a completed turn warrants a non-blocking background code review."""
    if turn_read_only:
        return (False, 'read_only')
    if sync_review_already_ran:
        return (False, 'already_reviewed_sync')
    if has_failure_signal or not tests_passed:
        return (False, 'tests_not_passed')
    real_files = real_code_files_for_async_review(changed_files)
    if not real_files:
        return (False, 'no_real_code_changes')
    if force_deferred:
        return (True, 'deferred_sync_review')
    if has_sensitive_changes(real_files) or has_high_risk_changed_files(real_files):
        return (True, 'sensitive_path')
    if len(real_files) >= ASYNC_REVIEW_MIN_FILES:
        return (True, 'large_file_count')
    if isinstance(changed_lines, int) and not isinstance(changed_lines, bool) and changed_lines >= ASYNC_REVIEW_MIN_LINES:
        return (True, 'large_line_diff')
    return (False, 'below_threshold')


def classify_quota_pool(model: str, host: str = '') -> str:
    """Classify a role's `(model, host)` into `'aiden_abundant' | 'gemini_scarce' | 'codex_official' | 'claude_other'`."""
    m = str(model or '').strip().lower()
    h = str(host or '').strip().lower()
    if any(m.startswith(f'{provider}/') for provider in ABUNDANT_POOL_PROVIDERS):
        return 'aiden_abundant'
    if m.startswith(_ABUNDANT_BARE_MODEL_PREFIXES) or m == 'gpt-6.1-sol':
        return 'aiden_abundant'
    if h == 'antigravity' or 'gemini' in m:
        return 'gemini_scarce'
    if h == 'codex' or m.startswith(_CODEX_OFFICIAL_MODEL_PREFIXES):
        return 'codex_official'
    return 'claude_other'


def _uses_custom_codex_channel(codex_profile, model_provider):
    return bool(codex_profile or model_provider not in ('', None, 'aiden_gw', 'openai'))


def _locked_team(team_cfg, company_only):
    if teams.is_company_only_team(team_cfg):
        return team_cfg
    if company_only:
        return {'channel_policy': {'mode': 'company_only'}}
    return None


def _company_target_error(team_cfg, *, host, model, model_provider='', codex_profile='', profile_provider='',
                          codex_cli_available=True, session_degraded=False, exclude_models=()):
    allowed, reason = teams.is_allowed_company_target(
        team_cfg, host=host, model=model, model_provider=model_provider,
        codex_profile=codex_profile, profile_provider=profile_provider,
    )
    if not allowed:
        return reason
    if not codex_cli_available:
        return 'Codex 命令行暂不可用'
    if session_degraded and (model_provider == 'aiden_gw' or model.startswith('aiden_gw/')):
        return 'Aiden 公司渠道暂不可用'
    if model and (model in exclude_models or model.removeprefix('aiden_gw/') in exclude_models):
        return '公司渠道模型暂不可用'
    return ''


def resolve_abundant_route(
    *,
    official_model: str = 'gpt-6.2-sol',
    route_resolver: Callable[..., dict[str, Any] | None] | None = None,
    codex_cli_available: bool = True,
    session_degraded: bool = False,
    exclude_models: Any = (),
    model: str = '',
    model_provider: str = '',
    codex_profile: str = '',
    profile_provider: str = '',
    company_only: bool = False,
    team_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve the active abundant-pool route (`aiden_gw` / future pools) with clean fallback metadata."""
    if teams._agentplan_target_disabled(model=model, model_provider=model_provider,
                                       codex_profile=codex_profile, profile_provider=profile_provider) or (
        teams._agentplan_target_disabled(model=official_model)
    ):
        return dict(use_abundant=False, model='', provider=None, codex_profile='', tier='unavailable',
                    fallback_from=None, unavailable_reason=teams._AGENTPLAN_DISABLED_REASON,
                    reason='agentplan_disabled')
    locked_team = _locked_team(team_cfg, company_only)
    if locked_team is not None or _uses_custom_codex_channel(codex_profile, model_provider):
        error = _company_target_error(
            locked_team, host='codex', model=model, model_provider=model_provider, codex_profile=codex_profile,
            profile_provider=profile_provider, codex_cli_available=codex_cli_available,
            session_degraded=session_degraded, exclude_models=exclude_models or (),
        ) if locked_team is not None else ''
        return {
            'use_abundant': False,
            'model': '' if error else model,
            'provider': None if error else (model_provider or None),
            'codex_profile': '' if error else codex_profile,
            'tier': 'unavailable' if error else 'configured',
            'fallback_from': None,
            'unavailable_reason': error or None,
            'reason': 'company_channel_unavailable' if error else 'configured_channel',
        }
    if session_degraded:
        return {
            'use_abundant': False,
            'model': official_model,
            'provider': None,
            'tier': 'official',
            'fallback_from': None,
            'unavailable_reason': None,
            'reason': 'session_aiden_degraded',
        }
    if not codex_cli_available:
        return {
            'use_abundant': False,
            'model': official_model,
            'provider': None,
            'tier': 'official',
            'fallback_from': None,
            'unavailable_reason': None,
            'reason': 'codex_cli_unavailable',
        }
    resolver = route_resolver if callable(route_resolver) else getattr(app_server_bridge, 'resolve_aiden_61_route', None)
    excluded = tuple(str(m).strip() for m in (exclude_models or ()) if str(m or '').strip())
    if callable(resolver):
        if excluded:
            try:
                route = resolver(official_model=official_model, exclude_models=excluded)
            except TypeError:
                route = resolver(official_model=official_model)
        else:
            route = resolver(official_model=official_model)
    else:
        route = None
    if not isinstance(route, dict):
        return {
            'use_abundant': False,
            'model': official_model,
            'provider': None,
            'tier': 'official',
            'fallback_from': None,
            'unavailable_reason': None,
            'reason': 'no_route_resolver',
        }

    provider = route.get('provider')
    model = str(route.get('model') or '').strip()
    if teams._agentplan_target_disabled(model=model, model_provider=provider,
                                       codex_profile=route.get('codex_profile'),
                                       profile_provider=route.get('profile_provider')):
        return dict(use_abundant=False, model='', provider=None, codex_profile='', tier='unavailable',
                    fallback_from=None, unavailable_reason=teams._AGENTPLAN_DISABLED_REASON,
                    reason='agentplan_disabled')
    if provider in ABUNDANT_POOL_PROVIDERS and model:
        return {
            'use_abundant': True,
            'model': model,
            'provider': str(provider),
            'tier': route.get('tier'),
            'fallback_from': route.get('fallback_from'),
            'unavailable_reason': None,
            'reason': str(route.get('reason') or 'abundant_available'),
        }

    reason = str(route.get('reason') or 'official_fallback')
    unavailable = route.get('aiden_unavailable_reason')
    if not unavailable and reason == 'aiden_gw_unavailable':
        unavailable = 'aiden_gw_unavailable'
    return {
        'use_abundant': False,
        'model': model or official_model,
        'provider': None,
        'tier': route.get('tier') or 'official',
        'fallback_from': route.get('fallback_from'),
        'unavailable_reason': unavailable,
        'reason': reason,
    }


def _is_antigravity_gemini_role(role: dict[str, Any]) -> bool:
    model = str(role.get('model') or '').strip().lower()
    return role.get('host') == 'antigravity' and model.startswith('gemini-')


def _is_aiden_gw_configured(
    *,
    official_model: str,
    route_resolver: Callable[..., dict[str, Any] | None] | None,
    codex_cli_available: bool,
) -> bool:
    if route_resolver is None:
        read_cfg = getattr(app_server_bridge, '_read_aiden_gw_config', None)
        return bool(read_cfg()) if callable(read_cfg) else False
    probe = resolve_abundant_route(
        official_model=official_model,
        route_resolver=route_resolver,
        codex_cli_available=codex_cli_available,
    )
    return probe.get('reason') not in ('no_aiden_gw', 'no_route_resolver', 'codex_cli_unavailable')


def resolve_step_route(
    role: dict[str, Any],
    *,
    action_mode: str | None,
    is_rework: bool = False,
    review_tier: str | None = None,
    all_low_risk_assets: bool = False,
    review_round: int = 1,
    warm_eligible: bool = False,
    explicit_effort: str | None = None,
    codex_cli_available: bool = True,
    route_resolver: Callable[..., dict[str, Any] | None] | None = None,
    session_degraded: bool = False,
    exclude_models: Any = (),
    company_only: bool = False,
    team_cfg: dict[str, Any] | None = None,
    profile_provider: str = '',
) -> dict[str, Any]:
    """Pure unified 3-pool route resolver for research, review, ops, code, and rework steps."""
    routed = dict(role or {})
    if teams._agentplan_target_disabled(model=routed.get('model'), model_provider=routed.get('model_provider'),
                                       codex_profile=routed.get('codex_profile'), profile_provider=profile_provider):
        routed.update(model='', model_provider='', codex_profile='',
                      company_channel_unavailable=teams._AGENTPLAN_DISABLED_REASON)
        return routed
    locked_team = _locked_team(team_cfg, company_only)
    model_provider = routed.get('model_provider') or ''
    codex_profile = routed.get('codex_profile') or ''
    if locked_team is not None:
        if teams.is_company_operator_app_exempt(locked_team, routed, action_mode=action_mode):
            routed.pop('company_channel_unavailable', None)
            return routed
        if teams.is_operator_personal_app_channel(locked_team, routed):
            fallback_targets = teams.role_company_channel_targets(routed)[1:]
            first_error = ''
            for idx, target in enumerate(fallback_targets):
                fallback_error = _company_target_error(
                    locked_team, host='codex', model=target['model'],
                    model_provider=target['model_provider'], codex_profile=target['codex_profile'],
                    codex_cli_available=codex_cli_available, session_degraded=session_degraded,
                    exclude_models=exclude_models or (),
                )
                if not fallback_error:
                    routed.update(target, harness='cli', fallback_channels=fallback_targets[idx + 1:])
                    routed.pop('company_channel_unavailable', None)
                    return routed
                first_error = first_error or fallback_error
            error = first_error or '当前步骤不允许个人桌面 App，未配置可用公司 CLI 备用通道'
        else:
            error = _company_target_error(
                locked_team, host=routed.get('host'), model=routed.get('model') or '',
                model_provider=model_provider, codex_profile=codex_profile, profile_provider=profile_provider,
                codex_cli_available=codex_cli_available, session_degraded=session_degraded,
                exclude_models=exclude_models or (),
            )
        if error:
            routed.update(model='', model_provider='', codex_profile='', company_channel_unavailable=error)
        else:
            routed.pop('company_channel_unavailable', None)
            routed['harness'] = 'cli'
        return routed
    if _uses_custom_codex_channel(codex_profile, model_provider):
        return routed
    base_id = teams.base_role_id(routed.get('id') or '')

    if action_mode == 'research':
        research_route_applied = routed.get('research_route_applied')
        if research_route_applied:
            if base_id == '1-2' and research_route_applied == LEGACY_TIERED_RESEARCH_ROUTE:
                route = resolve_abundant_route(
                    official_model='gpt-6.2-sol',
                    route_resolver=route_resolver,
                    codex_cli_available=codex_cli_available,
                    session_degraded=session_degraded,
                    exclude_models=exclude_models,
                )
                if route['use_abundant']:
                    routed['host'] = 'codex'
                    routed['harness'] = 'cli'
                    routed['model'] = route['model']
                    routed['effort'] = 'medium'
                    routed['worker_binding_role_id'] = '1-2#research'
                    routed['research_aiden_offloaded'] = True
                    if route.get('tier'):
                        routed['aiden_route_tier'] = route['tier']
                    if route.get('fallback_from'):
                        routed['aiden_fallback_from'] = route['fallback_from']
                elif route.get('unavailable_reason'):
                    routed['aiden_unavailable_reason'] = route['unavailable_reason']
                elif route.get('fallback_from'):
                    routed['aiden_route_tier'] = 'official'
                    routed['aiden_fallback_from'] = route['fallback_from']
            return routed

    if action_mode == 'review':
        if (
            review_tier == 'light'
            and bool(all_low_risk_assets)
            and review_round == 1
            and not warm_eligible
            and not str(explicit_effort or '').strip()
            and _is_antigravity_gemini_role(routed)
            and codex_cli_available
        ):
            route = resolve_abundant_route(
                official_model='gpt-6.2-sol',
                route_resolver=route_resolver,
                codex_cli_available=codex_cli_available,
                session_degraded=session_degraded,
                exclude_models=exclude_models,
            )
            if route['use_abundant']:
                routed.update(
                    host='codex',
                    harness='cli',
                    model=route['model'],
                    effort='medium',
                    permission_mode='read_only',
                    archive_mode='read_only',
                    session_policy='fresh',
                    worker_binding_role_id=f'{base_id}#review#aiden-light',
                    review_aiden_offloaded=True,
                )
                if route.get('tier'):
                    routed['aiden_route_tier'] = route['tier']
                if route.get('fallback_from'):
                    routed['aiden_fallback_from'] = route['fallback_from']
            elif route.get('unavailable_reason'):
                routed['aiden_unavailable_reason'] = route['unavailable_reason']
            elif route.get('fallback_from'):
                routed['aiden_route_tier'] = 'official'
                routed['aiden_fallback_from'] = route['fallback_from']
        return routed

    if action_mode not in ('ops', 'code', 'research', None):
        return routed
    if routed.get('host') != 'codex' or base_id not in {'1-2', 'qa'}:
        return routed

    current_model = str(routed.get('model') or '').strip()
    if current_model not in {'', 'gpt-6.2-sol'}:
        return routed

    if base_id == '1-2' and action_mode == 'code' and bool(is_rework):
        if not session_degraded and _is_aiden_gw_configured(
            official_model=current_model or 'gpt-6.2-sol',
            route_resolver=route_resolver,
            codex_cli_available=codex_cli_available,
        ):
            routed['model'] = current_model or 'gpt-6.2-sol'
            routed['aiden_61_rework_escalated'] = True
        return routed

    route = resolve_abundant_route(
        official_model=current_model or 'gpt-6.2-sol',
        route_resolver=route_resolver,
        codex_cli_available=codex_cli_available,
        session_degraded=session_degraded,
        exclude_models=exclude_models,
    )
    if route['use_abundant']:
        routed['model'] = route['model']
        if route.get('tier'):
            routed['aiden_route_tier'] = route['tier']
        if route.get('fallback_from'):
            routed['aiden_fallback_from'] = route['fallback_from']
        if base_id == '1-2' and action_mode == 'research':
            routed['research_aiden_offloaded'] = True
    else:
        if route.get('unavailable_reason'):
            routed['aiden_unavailable_reason'] = route['unavailable_reason']
        if route.get('fallback_from'):
            routed['aiden_route_tier'] = 'official'
            routed['aiden_fallback_from'] = route['fallback_from']
    return routed


def resolve_gate_abundant_override(
    *,
    host: str,
    tier: str,
    explicit_model: str,
    default_model: str,
    allow_aiden_full: bool = False,
    route_resolver: Callable[..., dict[str, Any] | None] | None = None,
    session_degraded: bool = False,
    exclude_models: Any = (),
    codex_profile: str = '',
    model_provider: str = '',
    profile_provider: str = '',
    company_only: bool = False,
    team_cfg: dict[str, Any] | None = None,
    codex_cli_available: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Resolve optional abundant-pool model override and telemetry metadata for final_gate."""
    if teams._agentplan_target_disabled(model=explicit_model or default_model, model_provider=model_provider,
                                       codex_profile=codex_profile, profile_provider=profile_provider):
        return '', {'company_channel_unavailable': teams._AGENTPLAN_DISABLED_REASON}
    locked_team = _locked_team(team_cfg, company_only)
    if locked_team is not None:
        error = _company_target_error(
            locked_team, host=host, model=explicit_model or '', model_provider=model_provider,
            codex_profile=codex_profile, profile_provider=profile_provider, codex_cli_available=codex_cli_available,
            session_degraded=session_degraded, exclude_models=exclude_models or (),
        )
        if error:
            return '', {'company_channel_unavailable': error}
    if locked_team is not None or _uses_custom_codex_channel(codex_profile, model_provider):
        return explicit_model or '', {
            key: value for key, value in (('codex_profile', codex_profile), ('model_provider', model_provider))
            if value
        }
    selected_model = explicit_model or default_model
    extra: dict[str, Any] = {}
    if (tier == 'light' or (tier == 'full' and allow_aiden_full)) and host == 'codex' and not explicit_model:
        route = resolve_abundant_route(
            official_model=default_model,
            route_resolver=route_resolver,
            session_degraded=session_degraded,
            exclude_models=exclude_models,
        )
        if route['use_abundant']:
            selected_model = route['model']
            extra['model_provider'] = route['provider']
            if route.get('tier'):
                extra['aiden_route_tier'] = route['tier']
            if route.get('fallback_from'):
                extra['aiden_fallback_from'] = route['fallback_from']
        elif route.get('reason') not in ('no_aiden_gw', 'no_route_resolver', 'session_aiden_degraded'):
            if route.get('tier'):
                extra['aiden_route_tier'] = route['tier']
            if route.get('fallback_from'):
                extra['aiden_fallback_from'] = route['fallback_from']
            if route.get('unavailable_reason'):
                extra['aiden_unavailable_reason'] = route['unavailable_reason']
    return selected_model, extra


def _is_code_step(step: dict[str, Any]) -> bool:
    action = str(step.get('action_mode') or '').strip().lower()
    perm = str(step.get('permission_mode') or '').strip().lower()
    if action in _NON_CODE_ACTION_MODES or step.get('review_gate'):
        return False
    return action == 'code' or perm == 'write'


def _is_review_step(step: dict[str, Any]) -> bool:
    action = str(step.get('action_mode') or '').strip().lower()
    return action == 'review' or bool(step.get('review_gate'))


def _collect_unique_paths(paths: Any, *, limit: int | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in paths or ():
        norm = normalize_changed_path(raw)
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
            if limit is not None and len(out) >= limit:
                break
    return out


def _select_independent_reviewer(
    *,
    wave_steps: list[dict[str, Any]],
    team_cfg: dict[str, Any],
    current_role: dict[str, Any],
    write_role_ids: set[str],
    roles: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    raw_write_ids = {str(r).strip() for r in (write_role_ids or ()) if str(r or '').strip()}
    base_write_ids = {teams.base_role_id(r) for r in raw_write_ids}
    step_base_ids = {
        teams.base_role_id(str(step.get('role_id') or '').strip())
        for step in wave_steps
        if step.get('role_id')
    }

    def _eligible(role_obj: Any) -> bool:
        if not isinstance(role_obj, dict):
            return False
        rid = str(role_obj.get('id') or '').strip()
        if not rid or not role_obj.get('enabled', True):
            return False
        base_rid = teams.base_role_id(rid)
        return rid not in raw_write_ids and base_rid not in base_write_ids and base_rid not in step_base_ids

    entry_role_id = str((team_cfg or {}).get('entry_role') or '').strip()
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _add_candidate(role_obj: Any) -> None:
        if not _eligible(role_obj):
            return
        rid = str(role_obj['id']).strip()
        if rid not in seen_ids:
            seen_ids.add(rid)
            candidates.append(role_obj)

    if isinstance(current_role, dict) and current_role.get('id'):
        cur_id = str(current_role['id']).strip()
        if entry_role_id and cur_id == entry_role_id:
            _add_candidate(roles.get(cur_id, current_role))

    for pref_id in _DEFAULT_REVIEWER_IDS:
        if pref_id in roles:
            _add_candidate(roles[pref_id])

    for role_obj in (roles or {}).values():
        if isinstance(role_obj, dict) and role_obj.get('review_gate'):
            _add_candidate(role_obj)

    if not candidates:
        return None

    coder_used_codex = any(
        str(step.get('host') or '').strip().lower() == 'codex'
        or str((roles.get(str(step.get('role_id') or '').strip()) or {}).get('host') or '').strip().lower() == 'codex'
        or str((roles.get(teams.base_role_id(str(step.get('role_id') or '').strip())) or {}).get('host') or '').strip().lower() == 'codex'
        for step in wave_steps
    ) or any(
        str((roles.get(rid) or {}).get('host') or '').strip().lower() == 'codex'
        for rid in (raw_write_ids | base_write_ids)
    )
    if coder_used_codex:
        gemini_candidates = [c for c in candidates if _is_antigravity_gemini_role(c)]
        if gemini_candidates:
            return gemini_candidates[0]
    return candidates[0]


def decide_auto_chain_next(
    *,
    wave_steps: list[dict[str, Any]],
    team_cfg: dict[str, Any],
    current_role: dict[str, Any],
    write_role_ids: set[str],
    roles: dict[str, dict[str, Any]],
    auto_rework_count: int = 0,
    max_auto_rework: int = 1,
    has_remaining_delegations: bool = False,
    has_unanswered_followups: bool = False,
    budget_exhausted: bool = False,
    stage_budget_reached: bool = False,
    gate_enabled: bool = True,
    already_reviewed_clean: bool = False,
    explicit_code_review_requested: bool = False,
    defer_intermediate_sync_review: bool = False,
    review_role_selector: Callable[..., dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    """Pure deterministic state machine deciding whether to auto-chain review/rework or wake coordinator."""
    if not (team_cfg or {}).get('auto_chain', True) or not gate_enabled:
        return None
    if not wave_steps or has_remaining_delegations or has_unanswered_followups or budget_exhausted or stage_budget_reached:
        return None
    if any(step.get('worker_error') or step.get('blocked_or_waiting') for step in wave_steps):
        return None

    if all(_is_code_step(step) for step in wave_steps):
        if not (explicit_code_review_requested or (team_cfg or {}).get('sync_auto_review') is True):
            return None
        coord_id = str((current_role or {}).get('id') or '').strip()
        if coord_id and all(
            step.get('role_id') == coord_id and step.get('action_mode') != 'code'
            for step in wave_steps
        ):
            return None
        if any(step.get('has_failure_signal') or step.get('verification_passed') is False
               for step in wave_steps):
            return None
        if already_reviewed_clean:
            return None
        all_changed = _collect_unique_paths(
            path for step in wave_steps for path in (step.get('changed_files') or ())
        )
        if not all_changed:
            return None
        if is_pure_low_risk_asset_changes(all_changed, allow_svg_and_readme=True):
            return None

        prod_files = [f for f in all_changed if not is_low_risk_asset_path(f, allow_svg_and_readme=True)]
        if (defer_intermediate_sync_review and not explicit_code_review_requested
                and len(prod_files) < 5
                and not has_high_risk_changed_files(all_changed)
                and not has_sensitive_changes(all_changed)):
            return None

        if callable(review_role_selector):
            reviewer = review_role_selector(
                wave_steps=wave_steps,
                team_cfg=team_cfg,
                current_role=current_role,
                write_role_ids=write_role_ids,
                roles=roles,
            )
            if not isinstance(reviewer, dict) or not reviewer.get('id'):
                return None
            base_write_ids = {teams.base_role_id(r) for r in (write_role_ids or ()) if r}
            if reviewer['id'] in (write_role_ids or ()) or teams.base_role_id(reviewer['id']) in base_write_ids:
                return None
        else:
            reviewer = _select_independent_reviewer(
                wave_steps=wave_steps,
                team_cfg=team_cfg,
                current_role=current_role,
                write_role_ids=write_role_ids,
                roles=roles,
            )
            if reviewer is None:
                return None

        low_files = [f for f in all_changed if is_low_risk_asset_path(f, allow_svg_and_readme=True)]
        scope_paths = (prod_files + low_files)[:20]
        slices = [str(s.get('slice_label')).strip() for s in wave_steps if str(s.get('slice_label') or '').strip()]
        slice_note = f"（分片：{', '.join(slices[:4])}）" if slices else ''
        brief = (
            f"请对本轮代码变更执行只读独立代码审查{slice_note}，"
            f"重点核查：{', '.join(scope_paths[:6])}"
            + (f" 等 {len(all_changed)} 个文件。" if len(all_changed) > 6 else '。')
        )
        return {
            'action': 'auto_review',
            'target_role_id': reviewer['id'],
            'mode': 'review',
            'scope_paths': scope_paths,
            'brief': brief,
            'auto_chained_from': 'code_wave',
            'reason': 'deterministic_post_code_review',
        }

    if all(_is_review_step(step) for step in wave_steps):
        if auto_rework_count >= max_auto_rework:
            return None
        revise_steps: list[tuple[dict[str, Any], str]] = []
        for step in wave_steps:
            verdict = str(step.get('verdict') or '').strip().upper()
            findings = str(step.get('verdict_reason') or step.get('clean_reply') or '').strip()
            if verdict == 'REVISE' and findings:
                revise_steps.append((step, findings))
        if not revise_steps:
            return None

        base_writers = {teams.base_role_id(r) for r in (write_role_ids or ()) if str(r or '').strip()}
        if len(base_writers) != 1:
            return None
        coder_id = next(iter(base_writers))
        if roles:
            coder_role = roles.get(coder_id)
            if not isinstance(coder_role, dict) or not coder_role.get('enabled', True):
                return None

        target_scope = _collect_unique_paths(
            (
                path
                for step, _ in revise_steps
                for path in (*(step.get('scope_paths') or ()), *(step.get('changed_files') or ()))
            ),
            limit=20,
        )
        if not target_scope:
            target_scope = _collect_unique_paths(
                (
                    path
                    for step in wave_steps
                    for path in (*(step.get('scope_paths') or ()), *(step.get('changed_files') or ()))
                ),
                limit=20,
            )
        combined_findings = '；'.join(f for _, f in revise_steps)[:600]
        brief = f"请根据独立代码审查 REVISE 意见定向返工修复并完成针对性验证：{combined_findings}"
        return {
            'action': 'auto_rework',
            'target_role_id': coder_id,
            'mode': 'code',
            'verify_mode': 'targeted',
            'scope_paths': target_scope[:20],
            'brief': brief,
            'auto_chained_from': 'review_revise',
            'reason': 'deterministic_single_owner_rework',
        }

    return None


def is_light_readonly_inquiry(user_text):
    """Identify bounded read-only inquiries by intent, never by a short magic length."""
    text = re.sub(r'\s+', ' ', str(user_text or '')).strip()
    if not text or len(text) > 4000:
        return False
    if re.search(r'修改|改动|编码|代码编写|重构|设计|方案|部署|安装|修复|优化|实现|画图|画个|建表|写入|删除|执行|提交|发布|增加|添加|调整|开发|并发.*修|implement|refactor|deploy|install|fix|optimi[sz]e|design|write|delete|create|update', text, re.I):
        return False
    return bool(re.search(r'[？?]|是吧|吗|什么原因|现状|支持|是否|有没有|是不是|正常|怎么回事|问答|排查|复盘|看(?:下|一下|状态|原因)|解释|核对|分析.{0,8}(?:原因|耗时)|\b(?:why|explain|investigate|check|status|review)\b', text))


def validate_dispatch_handoff_admission(store, root_session_id, run_id, caller_role_id, tasks, *, data_dir=None):
    """Fail-fast MCP admission check for upward escalation and downward steward handoff."""
    team_info = teams.get_team_session(root_session_id, data_dir=data_dir)
    if not isinstance(team_info, dict) or not isinstance(team_info.get('config'), dict):
        return None
    from contextlib import suppress
    from tatai.core.orchestration import context_store, delegation_runtime

    cfg = team_info['config']
    state = team_info.get('state') or {}
    coord_id = teams.coordinator_role_id(cfg)
    roles = teams.active_roles(cfg)

    def match_role(raw):
        cleaned = str(raw or '').strip()
        if not cleaned:
            return None
        return next((
            r for r in roles
            if cleaned in (r['id'], r.get('mention'), '@' + r.get('mention', ''),
                           r.get('name'), '@' + r.get('name', ''))
        ), None)

    def fail(path, message):
        return {'ok': False, 'error': 'validation_failed',
                'validation_errors': [{'path': path, 'message': message}]}

    caller = match_role(caller_role_id) or {}
    for index, task in enumerate(tasks or ()):
        prefix = f'arguments.tasks[{index}]'
        raw_target = str(task.get('target_role') or '').strip()
        if task.get('escalate') is True:
            if cfg.get('mode') == 'pipeline':
                return fail(prefix + '.escalate', 'Upward escalation is not supported in pipeline mode')
            if caller_role_id == coord_id:
                return fail(prefix + '.escalate', 'Current role is already the senior coordinator and cannot escalate upward')
            if raw_target:
                matched = match_role(raw_target)
                if matched is None or matched['id'] != coord_id:
                    coord_role = match_role(coord_id)
                    label = '@' + (coord_role.get('mention') or coord_id) if coord_role else coord_id
                    return fail(prefix + '.target_role', f'Upward escalation must target the senior coordinator ({label})')
        if task.get('handoff_steward') is True:
            if cfg.get('mode') == 'pipeline' or cfg.get('execution_steward_enabled') is False:
                return fail(prefix + '.handoff_steward', 'Execution steward handoff is disabled for this team')
            if state.get('turn_read_only'):
                return fail(prefix + '.handoff_steward', 'Steward handoff is not allowed during a read-only turn')
            active_steward = state.get('execution_steward') or {}
            if active_steward.get('active') and active_steward.get('role_id') == caller_role_id:
                return fail(prefix + '.handoff_steward', 'Active execution steward cannot hand off stewardship again; escalate to coordinator if blocked')
            authorized = (
                caller_role_id == coord_id or caller.get('can_delegate')
                or teams.is_independent_single_agent_entry(cfg, caller_role_id)
            ) and caller.get('permission_mode') != 'read_only'
            if not authorized:
                return fail(prefix + '.handoff_steward', 'Current role is not authorized to hand off execution stewardship')
            is_auto = raw_target.lower() in ('', 'auto', 'steward')
            matched = None if is_auto else match_role(raw_target)
            if matched and (matched['id'] == coord_id or teams._role_level_rank(matched) > teams._role_level_rank(caller)):
                label = '@' + (matched.get('mention') or matched['id'])
                return fail(
                    prefix + '.handoff_steward',
                    f'Target {label} is a higher/coordinator role; use escalate=true without handoff_steward for upward escalation',
                )
            target = teams.resolve_execution_steward_role(
                cfg, caller_role_id, explicit_role_id=None if is_auto else (matched['id'] if matched else raw_target),
            )
            if (not target or target.get('permission_mode') not in ('write', 'standard')
                    or not teams._company_delegation_allowed(cfg, target)):
                return fail(prefix + '.target_role', 'Target role is not an eligible writable downward execution steward')
            turn_start_seq = int(state.get('turn_start_seq') or 0)
            if any(bool((e.get('meta') or {}).get('steward_handoff'))
                   for e in teams.list_ledger_entries(root_session_id, after_seq=turn_start_seq, data_dir=data_dir)):
                return fail(prefix + '.handoff_steward', 'Execution steward handoff can only occur once per turn')
            spec_epoch_at = float(state.get('spec_epoch_at') or 0.0)
            pub_res = {}
            if run_id:
                with suppress(KeyError):
                    pub_res = context_store.read_published_spec(store, root_session_id, run_id=run_id)
            if not pub_res.get('spec'):
                pub_res = context_store.read_published_spec(store, root_session_id, active_only=True, min_updated_at=spec_epoch_at)
            bb = context_store.get_blackboard(store, root_session_id)
            if spec_epoch_at > 0 and float((bb or {}).get('updated_at') or 0.0) < spec_epoch_at:
                bb = None
            locked_spec = (
                teams.latest_turn_spec(root_session_id, after_seq=turn_start_seq, data_dir=data_dir)
                or (state.get('active_locked_spec') or {}).get('text') or ''
            )
            scopes = task.get('scope_paths') or () if task.get('task_kind') == 'code' else ()
            commands = task.get('verify_commands') or () if task.get('task_kind') == 'code' else ()
            contract, _ = delegation_runtime.resolve_steward_contract(
                locked_spec=locked_spec, published_spec=pub_res.get('spec') or None,
                blackboard=bb, wave_file_boundaries=scopes, wave_verify_commands=commands,
            )
            if not contract['file_boundaries']:
                return fail(
                    prefix + '.handoff_steward',
                    'Steward handoff requires a locked contract with explicit file_boundaries; call tower_publish_spec first or dispatch a regular task without handoff_steward',
                )
    return None
