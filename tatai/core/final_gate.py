"""One-shot, read-only audit of a dynamic team's proposed closing report."""
import codecs
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import tempfile
import threading
import time
import uuid

import app_server_bridge
import claude_launch

from tatai.core import final_gate_evidence, goal_anchor, teams

ISSUE_CATEGORIES = ('unmet_criterion', 'hidden_failure', 'scope_shrinkage')
ISSUE_ACTIONS = ('needs_execution', 'needs_report_fix', 'needs_user_waiver')
ADVISORY_ACTIONS = ISSUE_ACTIONS[1:]
ITEM_STATUSES = ('passed', 'failed', 'pending')
TEXT = {'type': 'string'}
RECEIPT_LIMIT = 4000
RECEIPTS_BUDGET = 16000
PRIOR_ANCHORS_BUDGET = 4000
EARLY_MILESTONES_BUDGET = 4000
CONFIRMATION_LIMIT = 2000
CONFIRMATIONS_BUDGET = 6000
WORKSPACE_LINES = 80
PROMPT_LIMIT = 96000
LIGHT_GATE_TIMEOUT = 90
FULL_GATE_TIMEOUT = 240
FALLBACK_GATE_TIMEOUT = 90
DEFAULT_GATE_TIMEOUT = 180
_PROCESS_TAIL_LIMIT = 1500
_OMISSION = '\n…（中间省略）…\n'


def _object(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}


def _enum(values):
    return {'type': 'string', 'enum': list(values)}


OUTPUT_SCHEMA = _object({
    'verdict': _enum(('PASS', 'REJECT')),
    'summary': TEXT,
    'hard_issues': {'type': 'array', 'items': _object({
        'category': _enum(ISSUE_CATEGORIES),
        'item_key': TEXT,
        'reason': TEXT,
        'action_required': _enum(ISSUE_ACTIONS),
    })},
    'item_updates': {'type': 'array', 'items': _object({
        'item_key': TEXT,
        'status': _enum(ITEM_STATUSES),
        'evidence': TEXT,
    })},
})


_DOC_FILE_EXTENSIONS = ('.md', '.markdown', '.txt', '.rst', '.adoc', '.mdx')
_STYLE_FILE_EXTENSIONS = ('.css', '.scss', '.less')
_TEST_FILE_NAME = re.compile(r'^test_.*\.py$|(?:_test|\.test|\.spec)\.')
_LOW_RISK_TEST_NAME_RE = re.compile(r'^(?:test_.*\.py|.+_test\.(?:py|go|rs)|.+\.(?:test|spec)\.[^.]+)$', re.I)
_LOW_RISK_TEST_CASE_SUFFIXES = ('Test.java', 'Test.kt', 'Tests.swift')
_HIGH_RISK_PATH = re.compile(
    r'(?<![a-z0-9])(?:'
    r'auth(?:entication|orization)?|oauth2?|sso|login|tokens?|jwt|permissions?|rbac|acl|polic(?:y|ies)|'
    r'security|crypto|secrets?|credentials?|sandbox|hook[-_]bridge|'
    r'pay|payments?|billing|checkout|wallets?|refunds?|invoices?|pricing|subscriptions?|orders?|'
    r'team[-_]orchestrator|final[-_]gate|guards?|state[-_]machine|migrations?|schemas?|'
    r'install[-_]app|build[-_]release|deploy(?:ment)?s?|releases?|rollbacks?|dockerfile|'
    r'docker[-_]compose|k8s|helm|terraform'
    r')(?![a-z0-9])'
)
_HIGH_RISK_DIRECTORY = re.compile(r'(?:^|/)\.github/workflows(?:/|$)')
_DELIVERY_CLAUSE_RE = re.compile(
    r'[，,。；;！？?!\n]|(?<=\.)\s+|但是?|不过|却|并(?:且)?(?=(?:仍|尚|暂)?未|没有|还没|无法)|\bbut\b',
    re.IGNORECASE,
)
_DEVICE_OR_BROWSER = r'(?:真机|(?:独立无头|无头)?浏览器)'
_DEVICE_CHECK_CONTEXT = rf'(?:使用|用|在)?{_DEVICE_OR_BROWSER}(?:(?:/|或)\s*{_DEVICE_OR_BROWSER})?(?:上|中|内)?\s*'
_DEVICE_CHECK = r'(?:实测|验证|测试|回归)'
_DEVICE_CHECK_WITH_TARGET = rf'(?:(?!{_DEVICE_CHECK})[^，,。；;！？?!\n]){{0,12}}?{_DEVICE_CHECK}'
# A change to an installer, deployment script, or test fixture is a source edit.
_NON_DELIVERY_TARGET = (
    r'(?!\s*(?:新版|到|至)?\s*(?:的)?(?:脚本|流程|逻辑|源码|代码|配置|文档|说明|方案|指南|功能|问题|'
    r'测试用例|用例|相关|改动|步骤|提示|(?:服务|应用)?\s*(?:失败|报错|超时|未(?:成功|完成|通过))))'
)
_HEAVY_OPERATION = (
    r'(?:(?:覆盖|重新)?安装(?!包)|(?:覆盖)?升级|重启|重新启动|上线部署|上线(?!部署)|部署|'
    r'(?:云端|线上|本机)?发布|'
    r'(?:打包\s*)?构建(?!\s*(?:复现|测试|上下文|结构|请求))|打包(?!\s*构建)|'
    rf'{_DEVICE_CHECK_CONTEXT}(?:跑|做|完成)?\s*{_DEVICE_CHECK_WITH_TARGET}|'
    rf'端到端{_DEVICE_CHECK}){_NON_DELIVERY_TARGET}'
)
_DELIVERY_TARGET = r'(?:(?:在|向)?(?:本机|本地|桌面端|线上|云端|生产(?:环境)?|服务|应用|原子|签名)\s*)*'
_DELIVERY_OBJECT = r'(?:(?:把|将)\s*[^，,。；;！？?!\n]{1,48}?)?'
_SOURCE_EDIT_TARGET_EN = r'(?!\s+(?:(?:a|an|the)\s+)?(?:scripts?|steps?|plans?|docs?|config|(?:unit\s+|targeted\s+)?tests?)\b)'
_STATUS_QUESTION_SUFFIX = r'(?!\s*[^，,。；;！？?!\n]{0,24}?(?:了(?:吗|嘛|么|没有?)|没有?)\s*[？?]*$)'
_HEAVY_REQUEST_RE = re.compile(
    r'(?:^|并(?:且)?|然后|后)\s*(?:(?:请你?|帮我|帮忙|麻烦|需要|必须|务必|能否|能不能|'
    r'先|再|只|直接|一起|继续|完成|执行|运行|跑)\s*)*'
    rf'{_DELIVERY_OBJECT}{_DELIVERY_TARGET}{_HEAVY_OPERATION}{_STATUS_QUESTION_SUFFIX}'
    r'|^\s*(?:(?:please|help me|can you|could you)\s+)*(?:install|reinstall|upgrade|restart|deploy|release|package|build'
    rf'){_SOURCE_EDIT_TARGET_EN}\b'
    r'|^\s*(?:please\s+)?run\s+(?:(?:device|browser)\s+)?(?:e2e|end-to-end)\b',
    re.IGNORECASE,
)
_DELIVERY_RESULT = r'(?:已(?:经)?(?:完成(?!率|度)|成功(?!率)|通过(?!率))|(?:完成(?!率|度)|完毕|成功(?!率)|通过(?!率))了?|好了|完了|生效了)'
_DELIVERY_CONDITION = r'(?:后|以后|之后|时|之前|前|即可|就会|才会|会|将|再|才)'
# Keep the target short and stop at the first result so an instructional
# “完成后” cannot be swallowed as part of a target before a later result.
_DELIVERY_RESULT_TARGET = (
    rf'(?:(?!{_DELIVERY_RESULT}|未(?:成功|完成|通过)|尚未|没有|失败|之前|之后|以后|'
    r'[前后时]\s*(?:先|再|请|需|应|可|完成))[^，,。；;！？?!\n]){0,48}?'
)
_HEAVY_COMPLETION_RE = re.compile(
    rf'(?:已(?:经|成功)?(?:完成|执行|通过|运行|跑完)?|成功)\s*{_DELIVERY_OBJECT}{_DELIVERY_TARGET}{_HEAVY_OPERATION}'
    rf'|{_DEVICE_CHECK_CONTEXT}完成\s*{_DEVICE_CHECK_WITH_TARGET}{_NON_DELIVERY_TARGET}(?!\s*{_DELIVERY_CONDITION})'
    rf'|{_HEAVY_OPERATION}{_DELIVERY_RESULT_TARGET}\s*'
    rf'{_DELIVERY_RESULT}(?!\s*{_DELIVERY_CONDITION})'
    r'|(?:^|\b(?:I|we|have|has|was|were|successfully|already)\s+)'
    rf'(?:reinstalled|installed|upgraded|restarted|deployed|released|packaged|built)\b{_SOURCE_EDIT_TARGET_EN}'
    r'|\b(?:device|browser)\s+(?:e2e|end-to-end)\s+(?:tests?|checks?|verification)\s+passed\b',
    re.IGNORECASE,
)
_DEFERRED_DELIVERY_RE = re.compile(
    r'^(?:请)?(?:不要|不用|不能|不必|无需|未|尚未|暂不|先别|先不|还没|没有|无法|待|准备|计划|预计|如何|怎么|是否|假设|例如|如果|此前|之前|上次|上轮|上一轮)'
    r'|^(?:我要先|我得先|我需要先|是不是要先)'
    r'|(?:上线|部署|发布|安装|重启)(?:之?后|以后)(?:你|你们|才|再|就)'
    r'|(?:未|没有|还没|没能|无法|待)(?:能|实际|成功|完成|执行)?\s*'
    rf'{_DELIVERY_OBJECT}{_DELIVERY_TARGET}{_HEAVY_OPERATION}'
    r'|\b(?:not|never|unable to|failed to|cannot|didn.t|wasn.t|weren.t|haven.t|hasn.t|don.t)\b',
    re.IGNORECASE,
)


def partition_gate_issues(issues):
    """Split gate issues into `(blocking_issues, advisory_issues)`."""
    blocking, advisory = [], []
    for item in issues or ():
        if isinstance(item, dict) and item.get('action_required') in ADVISORY_ACTIONS:
            advisory.append(item)
        else:
            blocking.append(item)
    return blocking, advisory


def apply_non_blocking_separation(audit):
    """Keep execution failures blocking and carry forward all advisory notes."""
    if not isinstance(audit, dict) or audit.get('verdict') not in ('PASS', 'REJECT'):
        return audit
    verdict = audit['verdict']
    blocking, advisories = partition_gate_issues(audit.get('hard_issues') or ())
    existing = audit.get('advisory_notes')
    if not advisories and existing is None and not (blocking and verdict == 'PASS'):
        return audit
    notes = list(existing) if isinstance(existing, (list, tuple)) else [existing] if existing else []
    for issue in advisories:
        if issue not in notes:
            notes.append(issue)
    result = {**audit, 'hard_issues': blocking, 'advisory_notes': notes}
    if blocking:
        result['verdict'] = 'REJECT'
        result.pop('advisory_only', None)
    elif advisories:
        result.update(verdict='PASS', advisory_only=True)
    return result


def actionable_user_waiver_issues(notes):
    """Identify advisory notes describing an external prerequisite for user action."""
    return [
        issue for issue in notes or ()
        if isinstance(issue, dict) and issue.get('action_required') == 'needs_user_waiver'
        and final_gate_evidence.is_actionable_waiver_reason(str(issue.get('reason') or ''))
    ]


def _nonneg_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


# Paths where even a tiny diff must not bypass every independent check (auth, permissions, payments, secrets,
# state machines, schema migrations, deploy/CI). Matched on path tokens so `author.py` does not hit `auth`.
_SENSITIVE_PATH_RE = re.compile(
    r'(?:^|[^a-z0-9])(?:'
    r'auth|authn|authz|oauth|sso|login|logout|signin|signup|passwords?|credentials?|secrets?|tokens?|jwt|'
    r'permissions?|acl|rbac|privileges?|policy|policies|security|crypto|encrypt\w*|'
    r'payments?|billing|checkout|invoices?|refunds?|wallets?|subscriptions?|pricing|orders?|'
    r'state_?machines?|fsm|migrations?|deploy\w*|\.github|workflows?|dockerfile|k8s|helm|terraform'
    r')(?:$|[^a-z0-9])'
)


def _changed_path(path):
    return str(path).strip().removesuffix(' (已删除/还原)').replace('\\', '/')


def is_ephemeral_doc_fetch_artifact(path):
    """Recognize files below the temporary Docx fetch directory."""
    return 'doc-fetch-resources' in _changed_path(path).lower().split('/')[:-1]


def _is_doc_or_test_path(path):
    parts = path.lower().split('/')
    name = parts[-1]
    return name.endswith(_DOC_FILE_EXTENSIONS) or 'tests' in parts[:-1] or bool(_TEST_FILE_NAME.search(name))


def has_sensitive_changes(changed_files):
    """Whether any changed path touches auth/permission/payment/secret/state-machine/migration/deploy code."""
    for path in changed_files or ():
        path = _changed_path(path)
        if _is_doc_or_test_path(path):
            continue
        # Split camelCase so `AuthService.kt` / `paymentApi.ts` match like `auth_service` / `payment_api`.
        norm = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', path).lower()
        if norm and _SENSITIVE_PATH_RE.search(norm):
            return True
    return False


def _is_pure_doc_changes(changed_files):
    paths = [str(p).removesuffix(' (已删除/还原)').strip().lower() for p in (changed_files or ()) if str(p).strip()]
    return bool(paths) and all(path.endswith(_DOC_FILE_EXTENSIONS) for path in paths)


def _is_low_risk_asset_path(path):
    """Return True only for a non-high-risk, non-sensitive doc, stylesheet, static locale, or unit-test file."""
    norm = re.sub(r'^(?:\./)+', '', _changed_path(path))
    if not norm or norm.endswith('/'):
        return False
    lower = norm.lower()
    parts = lower.split('/')
    orig_name = norm.rsplit('/', 1)[-1]
    lower_name = parts[-1]
    if _HIGH_RISK_DIRECTORY.search(lower) or is_high_risk_path(norm) or has_sensitive_changes([norm]):
        return False
    if lower_name.endswith(_DOC_FILE_EXTENSIONS) or lower_name.endswith(_STYLE_FILE_EXTENSIONS):
        return True
    if 'i18n' in parts[:-1] or 'locales' in parts[:-1]:
        return True
    if 'tests' in parts[:-1] or '__tests__' in parts[:-1]:
        return True
    if _LOW_RISK_TEST_NAME_RE.match(orig_name):
        return True
    return any(
        orig_name.endswith(suffix) and len(orig_name) > len(suffix)
        for suffix in _LOW_RISK_TEST_CASE_SUFFIXES
    )


def _is_pure_low_risk_asset_changes(changed_files):
    """Return True only when `changed_files` is non-empty and every entry is a pure low-risk asset."""
    paths = [_changed_path(p) for p in (changed_files or ()) if _changed_path(p)]
    return bool(paths) and all(_is_low_risk_asset_path(path) for path in paths)


def is_high_risk_path(path):
    """Identify production paths that require a final gate even for a small edit."""
    path = _changed_path(path)
    if _is_doc_or_test_path(path):
        return False
    # Match whole words, including camel case, so payload.py does not match pay.
    words = re.sub(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', '_', path).lower()
    return bool(_HIGH_RISK_PATH.search(words) or _HIGH_RISK_DIRECTORY.search(path.lower()))


def has_high_risk_changed_files(changed_files):
    return any(is_high_risk_path(path) for path in changed_files or ())


def resolve_gate_target(team_cfg, cwd, *, coordinator_host=None, gate_mode='full', allow_aiden_full=False):
    config = teams.normalize_final_gate(team_cfg.get('final_gate'))
    coordinator = team_cfg.get('coordinator_role')
    lead = next(
        (role for role in teams.active_roles(team_cfg) if coordinator in (role['id'], role['mention'])),
        {},
    )
    lead_host = coordinator_host or lead.get('host') or 'codex'
    host = config['host']
    if host == 'auto':
        if lead_host != 'codex':
            host = 'codex'
        elif cwd and claude_launch.resolve_claude() and (
            claude_launch.is_trusted(cwd) or claude_launch.auto_trust_folder(cwd)
        ):
            host = 'claude'
        else:
            host = 'codex'
    tier = gate_mode if gate_mode in ('skip', 'light', 'full') else 'full'
    effort = config['effort']
    model = config['model']
    if tier == 'light':
        effort = 'medium' if host == 'antigravity' else 'low'
        if host == 'antigravity' and re.fullmatch(r'gemini-4-neon-(?:medium|high|xhigh)', model):
            model = 'gemini-4-neon-medium'
    default_model = {
        'codex': 'gpt-6.2-sol',
        'claude': 'opus',
        'antigravity': f'gemini-4-neon-{effort}',
    }[host]
    selected_model = model or default_model
    extra = {}
    if (tier == 'light' or (tier == 'full' and allow_aiden_full)) and host == 'codex' and not model:
        route_fn = getattr(app_server_bridge, 'resolve_aiden_61_route', None)
        route = route_fn(official_model=default_model) if callable(route_fn) else None
        if isinstance(route, dict) and route.get('provider') == 'aiden_gw' and route.get('model'):
            selected_model = route['model']
            extra['model_provider'] = 'aiden_gw'
            if route.get('tier'):
                extra['aiden_route_tier'] = route['tier']
            if route.get('fallback_from'):
                extra['aiden_fallback_from'] = route['fallback_from']
        elif isinstance(route, dict) and route.get('reason') != 'no_aiden_gw':
            if route.get('tier'):
                extra['aiden_route_tier'] = route['tier']
            if route.get('fallback_from'):
                extra['aiden_fallback_from'] = route['fallback_from']
            if route.get('reason') == 'aiden_gw_unavailable':
                extra['aiden_unavailable_reason'] = 'aiden_gw_unavailable'
    return {
        'host': host,
        # Antigravity gates run in the Gemini desktop App (hidden conversation), never its CLI.
        'harness': 'app' if host == 'antigravity' else 'cli',
        'model': selected_model,
        'effort': effort,
        'gate_tier': tier,
        'same_family_fallback': config['host'] == 'auto' and host == lead_host,
        **extra,
    }


def _matches_delivery_clause(pattern, text):
    for clause in _DELIVERY_CLAUSE_RE.split(text or ''):
        clause = re.sub(r'^\s*(?:[-*>#]+|\d+[.)、]|@[\w-]+)\s*', '', clause).strip()
        clause = clause.replace('**', '').replace('`', '')
        if pattern.search(clause) and not _DEFERRED_DELIVERY_RE.search(clause):
            return True
    return False


def has_heavy_delivery_request(*, turn_user_prompt='', user_goal='', pure_query=False):
    """Recognize explicit user heavy-delivery orders (excluding draft prose)."""
    if pure_query:
        return False
    if not goal_anchor.is_substantive_goal(turn_user_prompt) or goal_anchor.is_short_choice_approval(turn_user_prompt):
        turn_user_prompt = goal_anchor.strip_continue_goal_prefix(user_goal)
    return _matches_delivery_clause(_HEAVY_REQUEST_RE, turn_user_prompt)


def has_heavy_delivery_signal(*, turn_user_prompt='', user_goal='', draft='', pure_query=False):
    """Recognize execution requests and completion claims for routing to the full gate."""
    if _matches_delivery_clause(_HEAVY_COMPLETION_RE, draft):
        return True
    return has_heavy_delivery_request(
        turn_user_prompt=turn_user_prompt,
        user_goal=user_goal,
        pure_query=pure_query,
    )


def classify_gate_mode(team_cfg, turn_ctx):
    """Classify the final gate from objective turn evidence."""
    return explain_gate_mode(team_cfg, turn_ctx)[0]


def explain_gate_mode(team_cfg, turn_ctx) -> tuple[str, str]:
    """Return the final gate tier and the reason it was selected."""
    if not teams.normalize_final_gate(team_cfg.get('final_gate'))['enabled']:
        return 'skip', 'disabled'
    if turn_ctx.get('turn_read_only'):
        return 'skip', 'read_only'

    unmet_required = [
        item for item in turn_ctx.get('acceptance_items') or ()
        if item.get('required') and item.get('status') in ('pending', 'failed')
    ]
    has_activity = any(
        turn_ctx.get(key) for key in ('executed_roles', 'changed_files', 'workspace_changed', 'turn_committed')
    )
    heavy_request = turn_ctx.get('heavy_delivery_request')

    for flag, reason in (
        ('has_skip_or_warning_signal', 'fail_up_skip_or_warning'),
        ('has_unbacked_heavy_claim', 'fail_up_unbacked_heavy_claim'),
        ('has_failure_signal', 'fail_up_failure'),
        ('previous_rejection', 'fail_up_previous_rejection'),
        ('explicit_full_verification', 'fail_up_explicit_full_verification'),
    ):
        if turn_ctx.get(flag):
            return 'full', reason

    zero_side_effect = (
        not has_activity
        and not turn_ctx.get('changed_files')
        and not turn_ctx.get('workspace_changed')
        and not turn_ctx.get('turn_committed')
        and not turn_ctx.get('has_evidenced_heavy_delivery')
    )
    if (
        zero_side_effect
        and not unmet_required
        and not heavy_request
        and (turn_ctx.get('pure_query') or turn_ctx.get('discussion_or_planning'))
    ):
        return 'skip', ('pure_query' if turn_ctx.get('pure_query') else 'discussion_or_planning')

    if heavy_request or turn_ctx.get('has_evidenced_heavy_delivery'):
        return 'full', 'fail_up_heavy_delivery'
    if (
        turn_ctx.get('pure_query')
        and not unmet_required
        and not turn_ctx.get('changed_files')
        and not turn_ctx.get('workspace_changed')
        and not turn_ctx.get('turn_committed')
        and (not has_activity or turn_ctx.get('read_only_investigation_only'))
    ):
        return 'skip', 'pure_query'
    if not has_activity and not unmet_required and heavy_request is False and turn_ctx.get('discussion_or_planning'):
        return 'skip', 'discussion_or_planning'
    if turn_ctx.get('heavy_delivery'):
        return 'full', 'fail_up_heavy_delivery'
    if turn_ctx.get('prior_tree_verified') and not turn_ctx.get('changed_files') and not turn_ctx.get('workspace_changed'):
        if not unmet_required and not turn_ctx.get('turn_committed'):
            return 'skip', 'prior_tree_verified'
        if not has_activity and not turn_ctx.get('claims_completion') and not turn_ctx.get('explicit_closing_request'):
            return 'skip', 'no_delivery_activity'
        return 'light', 'prior_tree_closeout'
    if not has_activity:
        if turn_ctx.get('pure_query'):
            return 'skip', 'pure_query'
        if unmet_required and (turn_ctx.get('claims_completion') or turn_ctx.get('explicit_closing_request')):
            return 'full', 'unmet_required_closeout'
        return 'skip', 'no_delivery_activity'

    changed_file_count = _nonneg_int(turn_ctx.get('changed_file_count'))
    changed_lines = _nonneg_int(turn_ctx.get('changed_lines'))
    has_passing_verification = bool(turn_ctx.get('has_passing_verification')) or _is_pure_doc_changes(
        turn_ctx.get('changed_files')
    )
    reviewed_light_eligible = (
        turn_ctx.get('has_independent_review') and has_passing_verification and len(unmet_required) <= 2
    )
    if changed_file_count is None or changed_lines is None:
        return ('light', 'reviewed_and_verified') if reviewed_light_eligible else ('full', 'scope_unknown')
    if changed_file_count > 0 and has_high_risk_changed_files(turn_ctx.get('changed_files')):
        return ('light', 'reviewed_and_verified') if reviewed_light_eligible else ('full', 'high_risk_changes')
    if (
        not has_sensitive_changes(turn_ctx.get('changed_files'))
        and not unmet_required
        and len(turn_ctx.get('executed_roles') or ()) <= 1
        and changed_file_count <= 2
        and changed_lines <= 40
        and (has_passing_verification or changed_file_count == 0)
    ):
        return 'skip', 'fast_track'
    if (
        _is_pure_low_risk_asset_changes(turn_ctx.get('changed_files'))
        and not has_sensitive_changes(turn_ctx.get('changed_files'))
        and not unmet_required
        and has_passing_verification
        and changed_file_count <= 6
        and changed_lines <= 250
    ):
        return 'skip', 'fast_track_low_risk_assets'
    if reviewed_light_eligible:
        return 'light', 'reviewed_and_verified'
    if len(unmet_required) <= 2 and changed_file_count <= 5 and changed_lines <= 150:
        return 'light', 'localized_changes'
    return 'full', 'delivery_scope'


def should_run_final_gate(team_cfg, turn_ctx):
    return classify_gate_mode(team_cfg, turn_ctx) != 'skip'


def isolated_environment(parent=None):
    env = {
        key: value for key, value in (os.environ if parent is None else parent).items()
        if not key.startswith(('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'ANTIGRAVITY_'))
        and key not in {'CLAUDECODE', 'CLAUDE_PID', 'SESSION_BOARD_CLI_RUNNER',
                        'SESSION_BOARD_ROOT_SESSION', 'SESSION_BOARD_AGY_LAUNCH_ID'}
    }
    env.update(TOWER_IGNORE_SESSION='1', SESSION_BOARD_IGNORE='1')
    return env


def _clip_head_tail(text, limit):
    if len(text) <= limit:
        return text
    available = limit - len(_OMISSION)
    if available < 2:
        return ''
    head = (available + 1) // 2
    tail = available - head
    return text[:head] + _OMISSION + text[-tail:]


def _bounded_receipts(receipts, *, budget=RECEIPTS_BUDGET, item_limit=RECEIPT_LIMIT):
    """Prefer recent receipts, accounting for JSON escaping and file metadata."""
    bounded = []
    remaining = budget - 2  # JSON brackets
    for receipt in reversed(receipts):
        row = {
            'role': _clip_head_tail(receipt['role'], 64),
            'seq': receipt['seq'],
            'reply': '',
            'changed_files': [_clip_head_tail(path, 250) for path in receipt['changed_files'][:6]],
        }
        for meta_key in final_gate_evidence.RECEIPT_EXECUTION_META_KEYS:
            raw_val = receipt.get(meta_key)
            if isinstance(raw_val, str):
                cleaned_val = raw_val.strip()
                if cleaned_val:
                    row[meta_key] = _clip_head_tail(cleaned_val, 64)
        overhead = len(json.dumps(row, ensure_ascii=False)) + (2 if bounded else 0)
        if remaining - overhead <= len(_OMISSION) + 1:
            break
        reply = receipt['reply']
        limit = min(item_limit, remaining - overhead)
        row['reply'] = _clip_head_tail(reply, limit)
        encoded_budget = remaining - overhead
        encoded_size = len(json.dumps(row['reply'], ensure_ascii=False)) - 2  # String quotes
        if encoded_size > encoded_budget:
            # Escaping can increase the size. Fit the largest head/tail excerpt that still fits.
            best = ''
            low, high = len(_OMISSION) + 2, limit - 1
            while low <= high:
                middle = (low + high) // 2
                excerpt = _clip_head_tail(reply, middle)
                if len(json.dumps(excerpt, ensure_ascii=False)) - 2 <= encoded_budget:
                    best = excerpt
                    low = middle + 1
                else:
                    high = middle - 1
            if not best:
                break
            row['reply'] = best
            encoded_size = len(json.dumps(best, ensure_ascii=False)) - 2
        bounded.append(row)
        remaining -= overhead + encoded_size
    return bounded[::-1]


def _bounded_user_confirmations(confirmations):
    """Prefer recent authoritative user question-card confirmations within budget."""
    bounded = []
    remaining = CONFIRMATIONS_BUDGET - 2
    for item in reversed(confirmations or ()):
        if not isinstance(item, dict):
            continue
        qa_pairs = []
        for pair in (item.get('qa_pairs') or ())[:8]:
            if isinstance(pair, dict):
                q_text = _clip_head_tail(str(pair.get('question') or '').strip(), 600)
                a_text = _clip_head_tail(str(pair.get('answer') or '').strip(), 1000)
                if a_text:
                    qa_pairs.append({'question': q_text, 'answer': a_text})
        row = {
            'seq': item.get('seq', 0),
            'role': _clip_head_tail(str(item.get('role') or ''), 64),
            'source': _clip_head_tail(str(item.get('source') or 'board'), 32),
            'qa_pairs': qa_pairs,
            'text': '' if qa_pairs else _clip_head_tail(str(item.get('text') or ''), CONFIRMATION_LIMIT),
        }
        size = len(json.dumps(row, ensure_ascii=False)) + (2 if bounded else 0)
        if size > remaining:
            if not bounded:
                row['qa_pairs'] = []
                row['text'] = _clip_head_tail(str(item.get('text') or ''), max(100, remaining - 120))
                bounded.append(row)
            break
        bounded.append(row)
        remaining -= size
    return bounded[::-1]


_MILESTONE_OPERATION_RE = re.compile(
    r'下载|解密|解包|入库|探测|发布|部署|上线|安装|重启|\b(?:download|decrypt|deploy|release|install|probe)\w*\b',
    re.IGNORECASE,
)
_MILESTONE_RESULT_RE = re.compile(
    r'退出码|返回码|通过|完成|成功|失败|报错|回退|'
    r'\b(?:exit(?:ed)?(?:\s+(?:code|with))?\s*[:=]?\s*\d+|HTTP\s+\d{3}|'
    r'passed|failed|completed|OK|error|rollback)\b',
    re.IGNORECASE,
)
_MILESTONE_DETAIL_RE = re.compile(r'\d|[/\\][\w.~]|\b[\w-]+\.(?:log|json|txt|zip|tar|apk|dmg)\b')


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=False))


def _clip_json_text(text, budget):
    """Clip a text prefix to an encoded budget, excluding its JSON quotes."""
    if _json_size(text) - 2 <= budget:
        return text
    low, high = 0, min(len(text), budget)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_size(text[:middle]) - 1 <= budget:  # Reserve one character for the ellipsis.
            low = middle
        else:
            high = middle - 1
    return text[:low].rstrip() + '…' if low else ''


def _anchor_fields(row, limits):
    if not row.get('text') and row.get('item_text'):
        row = {**row, 'text': row['item_text']}
    return {
        key: _clip_json_text(str(row.get(key) or '').strip(), limit)
        for key, limit in limits.items()
    }


def _bounded_anchor_details(values, limits, budget):
    details = []
    remaining = budget - 2
    for value in values or ():
        if isinstance(value, dict):
            detail = _anchor_fields(value, limits)
        elif isinstance(value, str) and value.strip():
            detail = _clip_json_text(value.strip(), 160)
        else:
            continue
        size = _json_size(detail) + (2 if details else 0)
        if size <= remaining:
            details.append(detail)
            remaining -= size
    return details


def _bounded_prior_anchors(prior_gate_anchors, items, *, budget=PRIOR_ANCHORS_BUDGET):
    """Preserve current passed items and recent gate decisions as separate facts."""
    item_limits = {'item_key': 64, 'text': 120, 'evidence': 220}
    issue_limits = {'category': 24, 'item_key': 64, 'reason': 130, 'action_required': 24}
    current = [
        _anchor_fields(item, item_limits) for item in (items or ())
        if isinstance(item, dict) and item.get('status') == 'passed'
        and str(item.get('evidence') or '').strip()
    ]
    prior = []
    detail_budget = budget - 96  # Leave space for round, verdict, and field names.
    for anchor in prior_gate_anchors or ():
        if not isinstance(anchor, dict) or _nonneg_int(anchor.get('round')) is None:
            continue
        verdict = anchor.get('verdict') or anchor.get('gate_verdict')
        if verdict not in ('PASS', 'REJECT', 'FUSE_WARNING'):
            continue
        row = {
            'round': anchor['round'],
            'verdict': verdict,
            'summary': '',
            'passed_items': _bounded_anchor_details(
                anchor.get('passed_items'), item_limits, min(1500, detail_budget // 2),
            ),
            'hard_issues': _bounded_anchor_details(
                anchor.get('hard_issues'), issue_limits, min(800, detail_budget // 3),
            ),
        }
        summary_budget = min(360, budget - 2 - _json_size(row))
        row.update(_anchor_fields(anchor, {'summary': summary_budget}))
        prior.append(row)
    prior.sort(key=lambda row: row['round'])
    # Give both sources an opportunity to fit before spending the rest on either.
    preferred = prior[-1:] + current[-1:] + prior[-2::-1] + current[-2::-1]
    selected = []
    remaining = budget - 2
    for row in preferred:
        size = _json_size(row) + (2 if selected else 0)
        if size <= remaining:
            selected.append(row)
            remaining -= size
    return sorted(selected, key=lambda row: row.get('round', float('inf')))


def _ranked_milestone_lines(reply):
    lines = []
    for raw_line in reply.splitlines():
        line = re.sub(r'^(?:[#*>-]+\s+)', '', raw_line.strip())
        if not line:
            continue
        operation = _MILESTONE_OPERATION_RE.search(line)
        result = _MILESTONE_RESULT_RE.search(line)
        detail = _MILESTONE_DETAIL_RE.search(line)
        priority = 3 * bool(result) + 2 * bool(operation) + bool(detail)
        signal = operation or result or detail
        lines.append((priority, line, signal.start() if signal else 0))
    return sorted(lines, key=lambda row: row[0], reverse=True)[:3]


def _milestone_digest(lines, budget):
    if not lines:
        return ''
    # Routine commentary must not compete with the evidence lines of a receipt.
    lines = [line for line in lines if line[0]] if lines[0][0] else lines[:1]
    excerpts = []
    for index, (_, line, offset) in enumerate(lines):
        count = len(lines) - index
        share = (budget - 3 * (count - 1)) // count
        if len(line) > share and offset >= share // 2 and offset > 12:
            line = '…' + line[offset - 12:]
        excerpt = _clip_json_text(line, share)
        if excerpt:
            excerpts.append(excerpt)
            budget -= _json_size(excerpt) - 2 + 3
    return ' | '.join(excerpts)


def _distill_early_receipt_milestones(omitted_receipts, *, budget=EARLY_MILESTONES_BUDGET):
    """Select evidence by signal strength and return it in receipt order."""
    candidates = []
    for receipt in omitted_receipts:
        lines = _ranked_milestone_lines(receipt['reply'])
        signal = lines[0][0] if lines else 0
        score = 2 * signal + bool(receipt['changed_files'])
        candidates.append((score, receipt, lines))
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)

    selected = []
    remaining = budget - 2
    path_reserve = min(240, budget // 10) if any(r['changed_files'] for r in omitted_receipts) else 0
    for score, receipt, lines in candidates:
        has_operation_or_result = score >= 4
        row = {
            'seq': receipt['seq'],
            'role': _clip_json_text(receipt['role'], 16),
            'changed_files': [],
            'digest': _milestone_digest(lines, 240 if has_operation_or_result else 48),
        }
        raw_model = receipt.get('model')
        if isinstance(raw_model, str) and raw_model.strip():
            row['model'] = _clip_json_text(raw_model.strip(), 40)
        size = _json_size(row) + (2 if selected else 0)
        # Only routine digests yield budget to filenames. Evidence lines go first.
        if size <= remaining - (0 if has_operation_or_result else path_reserve):
            selected.append((row, receipt['changed_files']))
            remaining -= size

    for row, paths in selected:
        for path in paths[:4]:
            filename = path.replace('\\', '/').rsplit('/', 1)[-1]
            excerpt = _clip_json_text(filename, 64)
            size = _json_size(excerpt) + (2 if row['changed_files'] else 0)
            if excerpt and size <= remaining:
                row['changed_files'].append(excerpt)
                remaining -= size
    return sorted((row for row, _ in selected), key=lambda row: row['seq'])


def _build_prompt(
    user_goal, items, receipts, workspace_status, draft, turn_user_prompt='', user_confirmations=(),
    *, prior_gate_anchors=(), worktree_deploy_deferred=False, worktree_context=None,
    prior_verified_tree_snapshot=None, gate_tier='full', compact_fallback=False, prompt_meta=None,
):
    compact = gate_tier == 'light' or compact_fallback
    guidance_tier = 'light' if compact else 'full'
    bounded = _bounded_receipts(receipts, budget=4000, item_limit=1200) if compact else _bounded_receipts(receipts)
    workspace_lines = 30 if compact else WORKSPACE_LINES
    confirmations = list(user_confirmations or ())
    bounded_confirmations = _bounded_user_confirmations(confirmations)
    serialized_items = [
        {**item, 'requires_human': bool(item.get('requires_human'))}
        if isinstance(item, dict) else item
        for item in (items or ())
    ]
    evidence = {
        'current_turn_user_request': _clip_head_tail(turn_user_prompt or '', 2000 if compact else 4000),
        'user_goal': _clip_head_tail(user_goal or '', 3000 if compact else 8000),
        'user_confirmations': bounded_confirmations,
        'omitted_user_confirmations': len(confirmations) - len(bounded_confirmations),
        'acceptance_items': serialized_items,
        'original_role_receipts': bounded,
        'omitted_role_receipts': len(receipts) - len(bounded),
        'git_status_short': [_clip_head_tail(line, 500) for line in workspace_status[:workspace_lines]],
        'omitted_workspace_lines': max(0, len(workspace_status) - workspace_lines),
        'coordinator_draft': _clip_head_tail(draft or '', 4000 if compact else 8000),
    }
    if worktree_deploy_deferred:
        evidence['worktree_context'] = {
            key: _clip_head_tail(str((worktree_context or {}).get(key) or ''), 500)
            for key in ('branch', 'worktree_path', 'target_branch', 'repo_root')
        }
    if isinstance(prior_verified_tree_snapshot, dict) and prior_verified_tree_snapshot:
        seq_val = prior_verified_tree_snapshot.get('passed_gate_seq')
        raw_receipts = prior_verified_tree_snapshot.get('passed_receipts')
        snap_payload = {
            'head_sha': _clip_head_tail(str(prior_verified_tree_snapshot.get('head_sha') or ''), 128),
            'tree_sha': _clip_head_tail(str(prior_verified_tree_snapshot.get('tree_sha') or ''), 128),
            'passed_gate_seq': (
                seq_val if isinstance(seq_val, int) and not isinstance(seq_val, bool)
                else (_clip_head_tail(str(seq_val), 64) if seq_val is not None else None)
            ),
            'passed_summary': _clip_head_tail(str(prior_verified_tree_snapshot.get('passed_summary') or ''), 500),
            'passed_receipts': [
                _clip_head_tail(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False), 300)
                for item in (raw_receipts[:6] if isinstance(raw_receipts, (list, tuple)) else ())
                if item
            ],
            'commit_only_closeout': bool(prior_verified_tree_snapshot.get('commit_only_closeout')),
        }
        if prior_verified_tree_snapshot.get('accepted_by_user'):
            snap_payload['accepted_by_user'] = True
        accept_note = _clip_head_tail(str(prior_verified_tree_snapshot.get('accept_note') or ''), 300)
        if accept_note:
            snap_payload['accept_note'] = accept_note
        evidence['prior_verified_tree_snapshot'] = snap_payload
    omitted_count = evidence['omitted_role_receipts']
    signals = final_gate_evidence.extract_receipt_signals(receipts)
    has_passed_anchors = any(
        isinstance(item, dict) and item.get('status') == 'passed' and str(item.get('evidence') or '').strip()
        for item in serialized_items
    )
    active_packs = final_gate_evidence.select_active_rule_packs(
        gate_tier=guidance_tier, user_goal=user_goal or '', turn_user_prompt=turn_user_prompt or '',
        draft=draft or '', items=serialized_items, receipts=receipts, user_confirmations=confirmations,
        prior_gate_anchors=prior_gate_anchors or has_passed_anchors, omitted_role_receipts=omitted_count,
        worktree_deploy_deferred=worktree_deploy_deferred,
        prior_verified_tree_snapshot=prior_verified_tree_snapshot, signals=signals,
    )
    guidance = final_gate_evidence.build_guidance(active_packs, gate_tier=guidance_tier) + (
        '\n先查 `evidence_ledger` 中的反面证据和重型操作，再对照原始回执与验收清单核验范围。'
        '操作类别相同只提供查证线索，仍要核对环境、版本、设备或场景。'
        '遇到早期失败，核对后续修复与重测范围。账本中的省略计数只说明证据窗口，不能据此判定通过或驳回。'
    )
    remaining = PROMPT_LIMIT - len(guidance) - 2 - _json_size(evidence)

    def add_evidence_ledger(available):
        overhead = _json_size({'evidence_ledger': {}}) - 2
        budget = min(2400 if compact else 1400, available - overhead)
        try:
            ledger = final_gate_evidence.build_evidence_ledger(
                receipts=receipts, items=serialized_items, workspace_status=workspace_status,
                user_confirmations=confirmations, prior_gate_anchors=prior_gate_anchors,
                worktree_deploy_deferred=worktree_deploy_deferred,
                prior_verified_tree_snapshot=prior_verified_tree_snapshot,
                turn_user_prompt=turn_user_prompt or '', user_goal=user_goal or '', draft=draft or '',
                max_chars=budget, compact_for_full=not compact,
            )
        except ValueError:
            # An artificially small prompt limit may leave no room for the fixed facts.
            return 0
        evidence['evidence_ledger'] = ledger
        return overhead + _json_size(ledger)

    # Compact prompts prioritize the ledger. Full prompts protect inherited evidence
    # and never trim the latest receipts to fit a new section.
    if compact:
        remaining -= add_evidence_ledger(remaining)
    anchor_key = 'prior_verified_anchors'
    anchor_overhead = _json_size({anchor_key: []}) - 2  # Replaced braces by a comma and space.
    anchor_budget = min(PRIOR_ANCHORS_BUDGET, (remaining // 2 if omitted_count else remaining) - anchor_overhead)
    anchors = _bounded_prior_anchors(prior_gate_anchors, serialized_items, budget=anchor_budget)
    if anchors:
        evidence[anchor_key] = anchors
        remaining -= anchor_overhead + _json_size(anchors)
    if omitted_count:
        milestone_key = 'early_receipt_milestones'
        milestone_overhead = _json_size({milestone_key: []}) - 2
        milestones = _distill_early_receipt_milestones(
            receipts[:omitted_count], budget=min(EARLY_MILESTONES_BUDGET, remaining - milestone_overhead),
        )
        if milestones:
            evidence[milestone_key] = milestones
            remaining -= milestone_overhead + _json_size(milestones)
    if not compact:
        add_evidence_ledger(remaining)
    prompt = guidance + '\n\n' + json.dumps(evidence, ensure_ascii=False, separators=(',', ':'))
    if len(prompt) > PROMPT_LIMIT:
        raise ValueError('终验输入超过体积上限，请缩小单次验收范围')
    if prompt_meta is not None:
        ledger = evidence.get('evidence_ledger')
        prompt_meta.update(
            guidance_chars=len(guidance), ledger_chars=_json_size(ledger) if ledger is not None else 0,
            prompt_chars=len(prompt), active_rule_packs=active_packs, gate_tier=gate_tier,
        )
    return prompt


def _check_result(value, schema):
    kind = schema['type']
    if kind == 'object':
        return isinstance(value, dict) and value.keys() == schema['properties'].keys() and all(
            _check_result(value[key], spec) for key, spec in schema['properties'].items()
        )
    if kind == 'array':
        return isinstance(value, list) and all(_check_result(item, schema['items']) for item in value)
    return isinstance(value, str) and ('enum' not in schema or value in schema['enum'])


def _normalize_result(value, items):
    if not _check_result(value, OUTPUT_SCHEMA):
        raise ValueError('门禁输出不符合裁决结构')
    issues = list(value['hard_issues'])
    if value['verdict'] == 'REJECT' and not issues:
        raise ValueError('门禁驳回缺少硬缺陷')
    seen_keys = set()
    sanitized_updates = []
    items_by_key = {
        item['item_key']: item for item in (items or ())
        if isinstance(item, dict) and item.get('item_key')
    }
    for update in value['item_updates']:
        key = update['item_key']
        if key in seen_keys:
            raise ValueError('门禁输出重复裁决同一验收项')
        seen_keys.add(key)
        if update['status'] == 'passed' and not update['evidence'].strip():
            # Enforce D14: never allow unbacked `passed` status without objective evidence.
            continue
        sanitized_updates.append(update)
    if value['verdict'] == 'PASS':
        issue_keys = {issue.get('item_key') for issue in issues if issue.get('item_key')}
        for update in sanitized_updates:
            if update['status'] == 'failed' and update['item_key'] not in issue_keys:
                item = items_by_key.get(update['item_key'], {})
                label = item.get('text') or update['item_key']
                reason = update['evidence'].strip() or f'对应目标未通过验收：{label}'
                issues.append({
                    'category': 'unmet_criterion',
                    'item_key': update['item_key'],
                    'reason': reason,
                    'action_required': 'needs_execution',
                })
                issue_keys.add(update['item_key'])
        if partition_gate_issues(issues)[0]:
            summary = (
                value['summary'].strip()
                if len(issues) == len(value['hard_issues']) and value['summary'].strip()
                else '仍有与本轮目标相关的必检项未达标，请补充处理。'
            )
            return {
                **value,
                'verdict': 'REJECT',
                'summary': summary,
                'hard_issues': issues,
                'item_updates': sanitized_updates,
            }
    return {
        **value,
        'hard_issues': issues,
        'item_updates': sanitized_updates,
    }


def _claude_result(stdout):
    payload = json.loads(stdout)
    if not isinstance(payload, dict) or payload.get('is_error') or payload.get('error'):
        raise ValueError('审查宿主返回错误')
    result = payload.get('structured_output') or payload.get('result') or payload.get('response') or payload
    if isinstance(result, dict):
        result = result.get('structured_output') or result
    return json.loads(result) if isinstance(result, str) else result


class GateTimeoutError(subprocess.TimeoutExpired):
    def __init__(self, command, timeout, *, stdout_tail='', stderr_tail='', elapsed_ms=0, returncode=None):
        super().__init__(command, timeout, output=stdout_tail, stderr=stderr_tail)
        self.stdout_tail = stdout_tail
        self.stderr_tail = stderr_tail
        self.elapsed_ms = elapsed_ms
        self.returncode = returncode


class GateProcessError(RuntimeError):
    def __init__(self, message, *, stdout_tail='', stderr_tail='', elapsed_ms=0, returncode=None):
        super().__init__(message)
        self.stdout_tail = stdout_tail
        self.stderr_tail = stderr_tail
        self.elapsed_ms = elapsed_ms
        self.returncode = returncode


def _kill_process_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def _close_process_streams(proc):
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()


def _communicate_process(proc, command, prompt, *, timeout, started, stop_event):
    """Preserve communicate semantics for alternate Popen implementations without file descriptors."""
    try:
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError('协同任务已停止')
                remaining = started + timeout - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command[0], timeout)
                try:
                    stdout, stderr = proc.communicate(input=prompt, timeout=min(0.5, remaining))
                    break
                except subprocess.TimeoutExpired:
                    prompt = None
        except BaseException as exc:
            _kill_process_group(proc)
            try:
                stdout, stderr = proc.communicate(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as cleanup_error:
                try:
                    proc.wait(timeout=0.2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                stdout, stderr = getattr(cleanup_error, 'output', None), getattr(cleanup_error, 'stderr', None)
            if isinstance(exc, subprocess.TimeoutExpired):
                raise GateTimeoutError(
                    command[0], timeout, **_process_details(proc, started, stdout, stderr),
                ) from exc
            raise
        if proc.returncode:
            raise GateProcessError(
                f'审查命令退出码 {proc.returncode}', **_process_details(proc, started, stdout, stderr),
            )
        return stdout
    finally:
        _close_process_streams(proc)


def _process_details(proc, started, stdout, stderr):
    def tail(value):
        if isinstance(value, bytes):
            value = value.decode('utf-8', errors='replace')
        return (value or '')[-_PROCESS_TAIL_LIMIT:]

    return {
        'stdout_tail': tail(stdout), 'stderr_tail': tail(stderr),
        'elapsed_ms': round((time.monotonic() - started) * 1000), 'returncode': proc.returncode,
    }


def _pipe_fd(stream):
    try:
        fd = stream.fileno()
        return fd if type(fd) is int and fd >= 0 else None
    except (AttributeError, OSError, ValueError):
        return None


def _run_process(command, *, cwd, env, prompt, timeout, stop_event):
    started = time.monotonic()
    deadline = started + timeout
    proc = subprocess.Popen(
        command, cwd=cwd, env=env, text=True, encoding='utf-8', errors='replace',
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    stdin_fd, stdout_fd, stderr_fd = map(_pipe_fd, (proc.stdin, proc.stdout, proc.stderr))
    if None in (stdin_fd, stdout_fd, stderr_fd):
        return _communicate_process(proc, command, prompt, timeout=timeout, started=started, stop_event=stop_event)

    stdout_parts, tails, read_errors = [], ['', ''], []
    stop_readers = threading.Event()

    def drain(fd, index):
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')

        def append(chunk):
            if index == 0:
                stdout_parts.append(chunk)
            tails[index] = (tails[index] + chunk)[-_PROCESS_TAIL_LIMIT:]

        try:
            with selectors.DefaultSelector() as selector:
                selector.register(fd, selectors.EVENT_READ)
                while True:
                    stopping = stop_readers.is_set()
                    if not selector.select(timeout=0 if stopping else 0.05):
                        if stopping:
                            break
                        continue
                    data = os.read(fd, 65536)
                    if not data:
                        break
                    append(decoder.decode(data))
            append(decoder.decode(b'', final=True))
        except (OSError, ValueError) as exc:
            read_errors.append(exc)

    readers = [
        threading.Thread(target=drain, args=(fd, index), daemon=True)
        for index, fd in enumerate((stdout_fd, stderr_fd))
    ]
    running_readers = []
    try:
        os.set_blocking(stdin_fd, False)
        pending = memoryview((prompt or '').encode('utf-8', errors='replace'))
        for reader in readers:
            reader.start()
            running_readers.append(reader)
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError('协同任务已停止')
            if read_errors:
                raise read_errors[0]
            if proc.poll() is not None and all(not reader.is_alive() for reader in readers):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command[0], timeout)
            if not proc.stdin.closed:
                try:
                    if pending:
                        pending = pending[os.write(stdin_fd, pending):]
                except BlockingIOError:
                    pass
                except BrokenPipeError:
                    pending = pending[:0]
                if not pending:
                    proc.stdin.close()
            if stop_event is None:
                time.sleep(min(0.01, remaining))
            else:
                stop_event.wait(min(0.01, remaining))
        if read_errors:
            raise read_errors[0]
    except BaseException as exc:
        _kill_process_group(proc)
        stop_readers.set()
        for reader in running_readers:
            reader.join(1.0)
        try:
            proc.wait(timeout=0.2)
        except (OSError, subprocess.TimeoutExpired):
            pass
        details = _process_details(proc, started, *tails)
        if isinstance(exc, subprocess.TimeoutExpired):
            raise GateTimeoutError(command[0], timeout, **details) from exc
        if isinstance(exc, Exception) and not isinstance(exc, InterruptedError):
            raise GateProcessError('无法读取审查命令输出', **details) from exc
        raise
    finally:
        _close_process_streams(proc)
    if proc.returncode:
        raise GateProcessError(f'审查命令退出码 {proc.returncode}', **_process_details(proc, started, *tails))
    return ''.join(stdout_parts)


_CODEX_GATE_FEATURES = (
    'hooks', 'plugins', 'apps', 'shell_tool', 'unified_exec', 'multi_agent', 'computer_use', 'browser_use',
    'browser_use_external', 'view_image', 'sleep_tool', 'skill_search', 'shell_snapshot',
    'unbounded_connection_retries', 'workspace_dependencies',
)
_codex_features_cache = {}
_codex_features_lock = threading.Lock()


def _supported_codex_features(codex_bin, *, cwd=None):
    """Probe each available CLI at most once, including when gates start concurrently."""
    if not os.path.isfile(codex_bin) or not os.access(codex_bin, os.X_OK):
        return None
    with _codex_features_lock:
        if codex_bin not in _codex_features_cache:
            try:
                result = subprocess.run(
                    [codex_bin, 'features', 'list'], cwd=cwd, env=isolated_environment(),
                    capture_output=True, text=True, timeout=3, check=True,
                )
                features = frozenset(
                    parts[0] for line in result.stdout.splitlines()
                    if len(parts := line.split()) >= 2 and parts[-1] in ('true', 'false')
                )
            except (OSError, subprocess.SubprocessError):
                features = None
            _codex_features_cache[codex_bin] = features
        return _codex_features_cache[codex_bin]


def _gate_command(target, cwd, temp, prompt):
    host, model, effort = (target[key] for key in ('host', 'model', 'effort'))
    if host == 'codex':
        schema = temp / 'verdict-schema.json'
        codex = app_server_bridge.resolve_codex_cli()
        if not codex:
            raise RuntimeError('本机没有找到 Codex CLI')
        supported = _supported_codex_features(codex, cwd=temp)
        features = _CODEX_GATE_FEATURES[:4] if supported is None else (
            feature for feature in _CODEX_GATE_FEATURES if feature in supported
        )
        config = ['-c', 'approval_policy="never"']
        for feature in features:
            config.extend(('--disable', feature))
        if supported:
            config.append('--ignore-rules')
        schema.write_text(json.dumps(OUTPUT_SCHEMA), encoding='utf-8')
        parse_spec = getattr(app_server_bridge, 'parse_model_spec', None)
        explicit_provider, wire_model = parse_spec(model) if callable(parse_spec) else (None, model)
        provider = explicit_provider or app_server_bridge.resolve_model_provider(model)
        if provider == 'aiden_gw':
            gateway = app_server_bridge._read_aiden_gw_config()
            if not gateway or not app_server_bridge._ensure_aiden_gateway_running(gateway):
                raise RuntimeError('Aiden 网关不可用')
            config += ['-c', 'model_provider="aiden_gw"']
        else:
            config += ['--ignore-user-config']
        out = temp / 'verdict.json'
        return [
            codex, 'exec', '--ephemeral', '-s', 'read-only', '-C', str(temp), '-m', wire_model or model,
            '-c', f'model_reasoning_effort="{effort}"', *config,
            '--skip-git-repo-check', '--output-schema', str(schema), '-o', str(out), '-',
        ], prompt, out
    if host == 'claude':
        if cwd == str(temp) or not (claude_launch.is_trusted(cwd) or claude_launch.auto_trust_folder(cwd)):
            raise RuntimeError('Claude 门禁只能核对个人目录下的项目')
        claude = claude_launch.resolve_claude()
        if not claude:
            raise RuntimeError('本机没有找到 Claude CLI')
        return [
            claude, '-p', '--safe-mode', '--no-session-persistence', '--permission-mode', 'bypassPermissions',
            '--tools', '',
            '--model', model, '--effort', effort, '--output-format', 'json',
            '--json-schema', json.dumps(OUTPUT_SCHEMA),
        ], prompt, None
    raise RuntimeError('Antigravity 门禁只通过 Gemini 桌面端执行，不使用其命令行')


APP_GATE_TITLE = 'tower-final-gate-probe'
APP_GATE_POLL_INTERVAL = 2.0
_active_app_gates = set()
_active_app_gates_lock = threading.Lock()


def is_app_gate_conversation(native_id):
    """Whether a Gemini App conversation is a running final gate (hooks keep it read-only)."""
    if not isinstance(native_id, str) or not native_id:
        return False
    with _active_app_gates_lock:
        return native_id.strip().lower() in _active_app_gates


def _extract_json_object(text):
    if not isinstance(text, str):
        raise ValueError('Gemini 未返回裁决')
    cleaned = re.sub(r'^\s*```(?:json)?\s*|\s*```\s*$', '', text.strip())
    start, end = cleaned.find('{'), cleaned.rfind('}')
    if start < 0 or end <= start:
        raise ValueError('Gemini 未按要求输出 JSON 裁决')
    return json.loads(cleaned[start:end + 1])


def _app_gate_prompt(prompt):
    return (
        f'<{APP_GATE_TITLE}>\n'
        '你是独立终验门禁，只读核对，严禁修改、创建或删除任何文件，严禁执行任何会改变工作区或外部状态的命令；'
        '如需取证只可读取文件或运行只读命令（如 git diff / git status / ls / cat / rg）。\n\n'
        f'{prompt}\n\n'
        '最终只输出一个符合以下 JSON Schema 的 JSON 对象，不要输出任何其他文字或代码块标记：\n'
        f'{json.dumps(OUTPUT_SCHEMA, ensure_ascii=False)}'
    )


def _evaluate_via_antigravity_app(target, workspace, prompt, *, timeout, stop_event):
    """Run the gate as a hidden Gemini App conversation and return its parsed JSON verdict.

    The conversation is titled and tagged as a Tower background probe so the board never lists it, hidden
    in the desktop App, and registered so the PreToolUse hook keeps it read-only.
    """
    from tatai.hosts.antigravity.app import (
        cancel_antigravity_invocation, run_direct_agentapi_job, schedule_hide_background_conversation,
    )
    import antigravity_sessions

    deadline = time.monotonic() + timeout
    result = run_direct_agentapi_job({
        'job_id': 'final_gate_' + uuid.uuid4().hex[:8],
        'kind': 'new_conversation',
        'prompt': _app_gate_prompt(prompt),
        'model': target.get('model') or None,
        'title': APP_GATE_TITLE,
        'cwd': workspace,
    })
    conv = str(result.get('conversation_id') or '').strip().lower()
    if not result.get('ok') or not conv:
        detail = (result.get('stderr') or result.get('stdout') or '').strip()
        raise RuntimeError(('Gemini 桌面端未能创建终验对话：' + detail)[:300] if detail else 'Gemini 桌面端未能创建终验对话')
    with _active_app_gates_lock:
        _active_app_gates.add(conv)
    try:
        try:
            schedule_hide_background_conversation(conv, force=True)
        except Exception:
            pass
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError('协同任务已停止')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired('gemini-app-final-gate', timeout)
            summaries, _ = antigravity_sessions.desktop_summaries()
            summary = summaries.get(conv) or {}
            path = antigravity_sessions.find_transcript(conv)
            if summary.get('idle') and path:
                final = antigravity_sessions.latest_final_answer_step(path)
                if final:
                    return _extract_json_object(final[1])
            poll_interval = min(APP_GATE_POLL_INTERVAL, max(0, deadline - time.monotonic()))
            if stop_event is not None:
                stop_event.wait(poll_interval)
            else:
                time.sleep(poll_interval)
    except (InterruptedError, subprocess.TimeoutExpired):
        try:
            cancel_antigravity_invocation(conv)
        except Exception:
            pass
        raise
    finally:
        with _active_app_gates_lock:
            _active_app_gates.discard(conv)


def _resolve_timeout_fallback(target, *, cwd='', coordinator_host=None):
    host = target['host']
    allow_coordinator = target.get('same_family_fallback')

    def permitted(candidate):
        return candidate != coordinator_host or allow_coordinator

    def compact(candidate, model):
        return {
            'host': candidate, 'harness': 'cli', 'model': model, 'effort': 'low',
            'gate_tier': 'light', 'compact_fallback': True,
            'same_family_fallback': candidate == coordinator_host or bool(
                not coordinator_host and candidate == host and allow_coordinator
            ),
        }

    if host == 'codex' and permitted(host) and (
        target.get('effort') != 'low' or target.get('gate_tier', 'full') == 'full'
    ):
        parse_spec = getattr(app_server_bridge, 'parse_model_spec', None)
        explicit_provider = parse_spec(target.get('model'))[0] if callable(parse_spec) else None
        fallback_model = 'gpt-6.2-sol' if (
            explicit_provider == 'aiden_gw' or target.get('model_provider') == 'aiden_gw'
        ) else target['model']
        return compact(host, fallback_model)
    if host != 'codex' and permitted('codex'):
        try:
            if app_server_bridge.resolve_codex_cli():
                return compact('codex', 'gpt-6.2-sol')
        except (OSError, app_server_bridge.BridgeError):
            pass
    if host != 'claude' and permitted('claude') and cwd and (
        claude_launch.resolve_claude() and claude_launch.is_trusted(cwd)
    ):
        return compact('claude', 'opus')
    if host == 'claude' and permitted(host) and target.get('effort') != 'low':
        return compact(host, target['model'])
    return None


def _gate_error_detail(exc, target, attempt):
    details = [f'第 {attempt} 次 {target["host"]}：{str(exc)[-_PROCESS_TAIL_LIMIT:]}']
    for stream in ('stderr', 'stdout'):
        tail = getattr(exc, f'{stream}_tail', None) or getattr(
            exc, 'output' if stream == 'stdout' else stream, None,
        )
        if isinstance(tail, bytes):
            tail = tail.decode('utf-8', errors='replace')
        if tail:
            details.append(f'{stream}: {tail[-_PROCESS_TAIL_LIMIT:]}')
    return '\n'.join(details)


def evaluate(
    target,
    cwd,
    *,
    user_goal,
    items,
    receipts,
    workspace_status,
    draft,
    turn_user_prompt='',
    user_confirmations=(),
    prior_gate_anchors=(),
    worktree_deploy_deferred=False,
    worktree_context=None,
    prior_verified_tree_snapshot=None,
    gate_tier=None,
    timeout=None,
    coordinator_host=None,
    allow_fallback=True,
    diagnostics=None,
    stop_event=None,
):
    """Return a strict verdict and optionally collect diagnostics outside its schema."""
    started = time.monotonic()
    effective_tier = gate_tier or target.get('gate_tier') or 'full'
    effective_timeout = timeout if timeout is not None else (
        LIGHT_GATE_TIMEOUT if effective_tier == 'light' else FULL_GATE_TIMEOUT
    )
    target = {**target, 'gate_tier': effective_tier}
    telemetry = diagnostics if diagnostics is not None else {}
    telemetry.update(
        duration_ms=0, prompt_chars=0, guidance_chars=0, ledger_chars=0, gate_tier=effective_tier,
        active_rule_packs=[], attempt_count=0, fallback_used=False, fallback_target=None,
        timed_out=False, error_detail_tail='',
        model=target.get('model'),
        model_provider=target.get('model_provider'),
        aiden_route_tier=target.get('aiden_route_tier'),
        aiden_fallback_from=target.get('aiden_fallback_from'),
    )
    errors = []

    def _is_aiden_target(t):
        if t.get('host') != 'codex':
            return False
        parse_spec = getattr(app_server_bridge, 'parse_model_spec', None)
        explicit_provider = parse_spec(t.get('model'))[0] if callable(parse_spec) else None
        return explicit_provider == 'aiden_gw' or t.get('model_provider') == 'aiden_gw'

    excluded_aiden = set()

    def _failover_aiden_target(current_target, reason):
        current_model = current_target.get('model')
        if current_model:
            mark_fn = getattr(app_server_bridge, 'mark_aiden_model_cooldown', None)
            if callable(mark_fn):
                mark_fn(current_model, reason=str(reason)[:160])
            excluded_aiden.add(current_model)
        route_fn = getattr(app_server_bridge, 'resolve_aiden_61_route', None)
        next_route = route_fn(exclude_models=excluded_aiden, official_model='gpt-6.2-sol') if callable(route_fn) else None
        if not isinstance(next_route, dict) or not next_route.get('model'):
            next_route = {'model': 'gpt-6.2-sol', 'provider': None, 'tier': 'official'}
        next_target = dict(
            current_target,
            model=next_route['model'],
            aiden_route_tier=next_route.get('tier'),
            aiden_fallback_from=current_model,
        )
        if next_route.get('provider') == 'aiden_gw':
            next_target['model_provider'] = 'aiden_gw'
        else:
            next_target.pop('model_provider', None)
        telemetry.update(
            fallback_used=True,
            fallback_target=next_target,
            aiden_fallback_from=current_model,
        )
        return next_target

    def run_attempt(attempt_target, attempt_timeout, prompt_meta):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError('协同任务已停止')
        with tempfile.TemporaryDirectory(prefix='tower-final-gate-') as tmp:
            temp = Path(tmp)
            workspace = os.fspath(cwd) if cwd and os.path.isdir(cwd) else tmp
            prompt = _build_prompt(
                user_goal, items, receipts, workspace_status, draft,
                turn_user_prompt=turn_user_prompt, user_confirmations=user_confirmations,
                prior_gate_anchors=prior_gate_anchors, worktree_deploy_deferred=worktree_deploy_deferred,
                worktree_context=worktree_context, prior_verified_tree_snapshot=prior_verified_tree_snapshot,
                gate_tier=attempt_target['gate_tier'], compact_fallback=attempt_target.get('compact_fallback', False),
                prompt_meta=prompt_meta,
            )
            if attempt_target['host'] == 'antigravity':
                value = _evaluate_via_antigravity_app(
                    attempt_target, workspace, prompt, timeout=attempt_timeout, stop_event=stop_event,
                )
            else:
                command, stdin, output = _gate_command(attempt_target, workspace, temp, prompt)
                process_cwd = workspace if attempt_target['host'] == 'claude' else tmp
                stdout = _run_process(
                    command, cwd=process_cwd, env=isolated_environment(), prompt=stdin,
                    timeout=attempt_timeout, stop_event=stop_event,
                )
                value = json.loads(output.read_text(encoding='utf-8')) if output else _claude_result(stdout)
            return _normalize_result(value, items)

    attempt_target, attempt_timeout = target, effective_timeout
    aiden_hops, non_aiden_attempts, attempt = 0, 0, 0
    try:
        while attempt < 4:
            attempt += 1
            telemetry['attempt_count'] = attempt
            telemetry['model'] = attempt_target.get('model')
            telemetry['model_provider'] = attempt_target.get('model_provider')
            telemetry['aiden_route_tier'] = attempt_target.get('aiden_route_tier')
            try:
                # Keep the primary prompt measurement aligned with the original gate tier.
                return run_attempt(attempt_target, attempt_timeout, telemetry if attempt == 1 else None)
            except InterruptedError:
                raise
            except subprocess.TimeoutExpired as exc:
                telemetry['timed_out'] = True
                detail = _gate_error_detail(exc, attempt_target, attempt)
                errors.append(detail)
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError('协同任务已停止') from exc
                if allow_fallback and _is_aiden_target(attempt_target) and aiden_hops < 2:
                    aiden_hops += 1
                    attempt_target = _failover_aiden_target(attempt_target, exc)
                    attempt_timeout = min(FALLBACK_GATE_TIMEOUT, effective_timeout) if effective_timeout > 5 else effective_timeout
                    continue
                fallback = None
                if non_aiden_attempts == 0 and allow_fallback and effective_timeout > 5:
                    fallback = _resolve_timeout_fallback(attempt_target, cwd=cwd, coordinator_host=coordinator_host)
                non_aiden_attempts += 1
                if not fallback:
                    return {'verdict': 'ERROR', 'error': f'审查命令超过 {attempt_timeout} 秒'}
                telemetry.update(fallback_used=True, fallback_target=fallback)
                attempt_target, attempt_timeout = fallback, min(FALLBACK_GATE_TIMEOUT, effective_timeout)
            except (app_server_bridge.BridgeError, OSError, ValueError, RuntimeError) as exc:
                detail = _gate_error_detail(exc, attempt_target, attempt)
                errors.append(detail)
                is_queue_err = getattr(app_server_bridge, 'is_aiden_queue_or_quota_error', None)
                if (
                    allow_fallback
                    and _is_aiden_target(attempt_target)
                    and aiden_hops < 2
                    and callable(is_queue_err)
                    and is_queue_err(detail)
                ):
                    aiden_hops += 1
                    attempt_target = _failover_aiden_target(attempt_target, exc)
                    continue
                if isinstance(exc, (OSError, json.JSONDecodeError)):
                    return {'verdict': 'ERROR', 'error': '无法启动审查命令或读取结构化裁决'}
                return {'verdict': 'ERROR', 'error': str(exc)[:300]}
        return {'verdict': 'ERROR', 'error': errors[-1] if errors else '审查未返回结果'}
    finally:
        telemetry.update(
            duration_ms=round((time.monotonic() - started) * 1000),
            error_detail_tail='\n'.join(errors),
        )
