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

from tatai import identity
from tatai.core import concurrency, final_gate_evidence, goal_anchor, team_policy, teams

ISSUE_CATEGORIES = ('unmet_criterion', 'hidden_failure', 'scope_shrinkage')
ISSUE_ACTIONS = ('needs_execution', 'needs_report_fix', 'needs_user_waiver', 'disclosed_blocker')
ADVISORY_ACTIONS = ('needs_report_fix', 'needs_user_waiver', 'disclosed_blocker')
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
LIGHT_GATE_TIMEOUT = 60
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


_DOC_FILE_EXTENSIONS = team_policy.DOC_FILE_EXTENSIONS
_STYLE_FILE_EXTENSIONS = team_policy.STYLE_FILE_EXTENSIONS
_TEST_FILE_NAME = team_policy._TEST_FILE_NAME
_LOW_RISK_TEST_NAME_RE = team_policy._LOW_RISK_TEST_NAME_RE
_LOW_RISK_TEST_CASE_SUFFIXES = team_policy._LOW_RISK_TEST_CASE_SUFFIXES
_HIGH_RISK_PATH = team_policy.HIGH_RISK_PATH_RE
_HIGH_RISK_DIRECTORY = team_policy.HIGH_RISK_DIRECTORY_RE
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


def partition_gate_issues(issues, *, forbid_disclosed_blocker=False):
    """Split gate issues into `(blocking_issues, advisory_issues)`."""
    blocking, advisory = [], []
    for item in issues or ():
        if isinstance(item, dict) and item.get('action_required') in ADVISORY_ACTIONS:
            if item.get('action_required') == 'disclosed_blocker' and (
                forbid_disclosed_blocker or item.get('category') == 'hidden_failure'
            ):
                blocking.append({**item, 'action_required': 'needs_execution'})
            else:
                advisory.append(item)
        else:
            blocking.append(item)
    return blocking, advisory


def apply_non_blocking_separation(audit, *, forbid_disclosed_blocker=False):
    """Keep execution failures blocking and carry forward all advisory notes."""
    if not isinstance(audit, dict) or audit.get('verdict') not in ('PASS', 'REJECT'):
        return audit
    verdict = audit['verdict']
    raw_issues = audit.get('hard_issues') or ()
    blocking, advisories = partition_gate_issues(
        raw_issues, forbid_disclosed_blocker=forbid_disclosed_blocker,
    )
    existing = audit.get('advisory_notes')
    if (
        not advisories
        and existing is None
        and not (blocking and verdict == 'PASS')
        and blocking == list(raw_issues)
    ):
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


_SENSITIVE_PATH_RE = team_policy.SENSITIVE_PATH_RE


def _changed_path(path):
    return team_policy.normalize_changed_path(path)


def is_ephemeral_doc_fetch_artifact(path):
    """Recognize files below the temporary Docx fetch directory."""
    return 'doc-fetch-resources' in _changed_path(path).lower().split('/')[:-1]


def _is_doc_or_test_path(path):
    return team_policy.is_doc_or_test_path(path)


def has_sensitive_changes(changed_files):
    """Whether any changed path touches auth/permission/payment/secret/state-machine/migration/deploy code."""
    return team_policy.has_sensitive_changes(changed_files)


def _is_pure_doc_changes(changed_files):
    return team_policy.is_pure_doc_changes(changed_files)


def _is_low_risk_asset_path(path):
    """Return True only for a non-high-risk, non-sensitive doc, stylesheet, static locale, or unit-test file."""
    return team_policy.is_low_risk_asset_path(path, allow_svg_and_readme=False)


def _is_pure_low_risk_asset_changes(changed_files):
    """Return True only when `changed_files` is non-empty and every entry is a pure low-risk asset."""
    return team_policy.is_pure_low_risk_asset_changes(changed_files, allow_svg_and_readme=False)


def is_high_risk_path(path):
    """Identify production paths that require a final gate even for a small edit."""
    return team_policy.is_high_risk_path(path)


def has_high_risk_changed_files(changed_files):
    return team_policy.has_high_risk_changed_files(changed_files)


def _codex_cli_available():
    try:
        return bool(app_server_bridge.resolve_codex_cli())
    except (OSError, app_server_bridge.BridgeError):
        return False


def _company_review_config(target, team_cfg=None):
    if teams.is_company_only_team(team_cfg):
        return {'channel_policy': teams.team_channel_policy(team_cfg)}
    return target.get('_company_review_config')


def _codex_gate_channel(target):
    channel = app_server_bridge.resolve_codex_launch_channel(
        model=target.get('model'), model_provider=target.get('model_provider'),
        codex_profile=target.get('codex_profile'),
    )
    profile = channel['codex_profile']
    provider = channel['model_provider']
    if profile and channel['profile_info'] is None:
        raise RuntimeError(f'Codex 配置档案不存在：{profile}')
    if provider and provider != 'aiden_gw' and channel['provider_info'] is None:
        raise RuntimeError(f'Codex 模型服务商不存在：{provider}')
    return channel


def _validate_company_review_target(target, team_cfg):
    fields = {
        key: target.get(key) or '' for key in ('host', 'model', 'model_provider', 'codex_profile')
    }
    allowed, reason = teams.is_allowed_company_target(team_cfg, **fields)
    if not allowed:
        raise RuntimeError(reason)
    channel = _codex_gate_channel(target)
    profile_info = channel['profile_info'] or {}
    profile_provider = profile_info.get('model_provider') or ''
    provider = channel['model_provider']
    if not provider:
        raise RuntimeError('公司审查渠道未配置模型服务商')
    fields['model'] = channel['wire_model'] or profile_info.get('model') or ''
    if not fields['model']:
        raise RuntimeError('无法确认公司审查渠道使用的模型')
    if provider != profile_provider:
        fields['model_provider'] = provider
    allowed, reason = teams.is_allowed_company_target(team_cfg, profile_provider=profile_provider, **fields)
    if not allowed:
        raise RuntimeError(reason)
    return channel


def _company_review_candidate(role, team_cfg, *, effort, session_aiden_degraded=False, exclude_aiden_models=()):
    target = {
        'host': role.get('host'), 'harness': 'cli', 'effort': effort,
        **{key: role.get(key) or '' for key in ('model', 'codex_profile', 'model_provider')},
        '_company_review_config': _company_review_config({}, team_cfg),
    }
    try:
        channel = _validate_company_review_target(target, team_cfg)
    except (RuntimeError, app_server_bridge.BridgeError, OSError, ValueError):
        return None
    if channel['model_provider'] == 'aiden_gw' and (
        session_aiden_degraded
        or target['model'] in (exclude_aiden_models or ())
        or channel['wire_model'] in (exclude_aiden_models or ())
        or app_server_bridge.is_aiden_model_in_cooldown(target['model'])
    ):
        return None
    return target


def resolve_gate_target(
    team_cfg,
    cwd,
    *,
    coordinator_host=None,
    gate_mode='light',
    allow_aiden_full=False,
    session_aiden_degraded=False,
    exclude_aiden_models=(),
):
    raw_config = (team_cfg or {}).get('final_gate')
    config = teams.normalize_final_gate(raw_config)
    tier = gate_mode if gate_mode in {'skip', 'full'} else 'light'
    if teams.is_company_only_team(team_cfg):
        gate_fields = {
            'gate_tier': tier,
            'same_family_fallback': False,
        }
        if _codex_cli_available():
            roles = [role for role in teams.active_roles(team_cfg) if role.get('enabled', True)]
            roles.sort(key=lambda role: (
                not role.get('codex_profile'),
                role.get('model_provider') != 'aiden_gw' and not (role.get('model') or '').startswith('aiden_gw/'),
            ))
            explicit_target = {**raw_config, **config} if isinstance(raw_config, dict) else config
            if explicit_target['host'] == 'auto':
                explicit_target = dict(explicit_target, host='codex')
            for candidate in (explicit_target, *roles):
                target = _company_review_candidate(
                    candidate, team_cfg, effort=config['effort'],
                    session_aiden_degraded=session_aiden_degraded, exclude_aiden_models=exclude_aiden_models,
                )
                if target is not None:
                    return {**target, **gate_fields}
        return {
            **gate_fields, 'host': 'codex', 'harness': 'cli', 'model': '', 'effort': config['effort'],
            '_company_review_config': _company_review_config({}, team_cfg),
            'company_channel_unavailable': '终验门禁暂无可用的公司渠道',
        }
    coordinator = (team_cfg or {}).get('coordinator_role')
    lead = next(
        (role for role in teams.active_roles(team_cfg) if coordinator in (role['id'], role['mention'])),
        {},
    )
    lead_host = coordinator_host or lead.get('host') or 'codex'
    host = config['host']
    if host == 'auto':
        if _codex_cli_available():
            host = 'codex'
        elif cwd and claude_launch.resolve_claude() and (
            claude_launch.is_trusted(cwd) or claude_launch.auto_trust_folder(cwd)
        ):
            host = 'claude'
        else:
            host = 'codex'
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
    selected_model, extra = team_policy.resolve_gate_abundant_override(
        host=host,
        tier=tier,
        explicit_model=model,
        default_model=default_model,
        allow_aiden_full=allow_aiden_full,
        route_resolver=getattr(app_server_bridge, 'resolve_aiden_61_route', None),
        session_degraded=bool(session_aiden_degraded),
        exclude_models=exclude_aiden_models,
    )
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


_HOLD_OFF_OR_SCHEME_REVIEW_RE = re.compile(
    r'先(?:别|不要|不)(?:着急|急着)[做改动手]|'
    r'(?:^|[，,。；;！？?!\n]\s*)(?:你)?(?:先(?:别|不要|不)|暂(?:时)?不)(?:做|改|改代码|动|动代码|动手|写|写代码|实施|落地|编码)\s*(?:$|[，,。；;！？?!\n])|'
    r'先讨论|先沟通|先聊聊|先对齐|'
    r'给我(?:讲一下|讲讲|梳理一下|介绍下|说一下)[^\n。；;]{0,30}(?:方案|思路|设计|计划)|'
    r'(?:方案|设计|计划|草图|思路)\s*review|'
    r'给我\s*review(?!\s*(?:一下|下)?\s*(?:代码|改动|diff|pr|变更))',
    re.IGNORECASE,
)


def is_task_delivery_turn(
    *,
    turn_user_prompt='',
    user_goal='',
    pure_query=False,
    discussion_or_planning=False,
    turn_read_only=False,
    has_delivery_activity=False,
    read_only_investigation_only=False,
    has_task_imperative=False,
    has_pending_plan=False,
) -> tuple[bool, str]:
    """Return `(should_gate, reason)` distinguishing real task-delivery turns from consultations/Q&A."""
    if turn_read_only:
        return False, 'read_only'
    stripped_turn = str(turn_user_prompt or '').strip()
    stripped_goal = str(user_goal or '').strip()
    if stripped_turn and (
        _HOLD_OFF_OR_SCHEME_REVIEW_RE.search(stripped_turn)
        or (
            teams.is_planning_or_discussion_prompt(stripped_turn)
            and not teams._has_imperative_execution_clause(stripped_turn)
        )
    ):
        return False, 'discussion_or_planning'
    if pure_query:
        return False, 'pure_query'
    if discussion_or_planning and not has_task_imperative:
        return False, 'discussion_or_planning'
    if has_pending_plan and goal_anchor.is_execution_continuation(stripped_turn):
        return True, 'task_delivery'
    if read_only_investigation_only and not has_task_imperative:
        return False, 'consultation_read_only'
    if has_task_imperative or has_delivery_activity:
        return True, 'task_delivery'
    if (
        stripped_turn
        and not teams.is_acceptance_query(stripped_turn)
        and not teams.is_planning_or_discussion_prompt(stripped_turn)
        and teams._has_imperative_execution_clause(stripped_turn)
    ):
        return True, 'task_delivery'
    is_short_continuation = (
        not stripped_turn
        or not goal_anchor.is_substantive_goal(stripped_turn)
        or goal_anchor.is_short_choice_approval(stripped_turn)
        or (
            len(stripped_turn) <= 8
            and not teams.is_acceptance_query(stripped_turn)
            and not teams.is_planning_or_discussion_prompt(stripped_turn)
            and '?' not in stripped_turn
            and '？' not in stripped_turn
        )
    )
    if (
        is_short_continuation
        and goal_anchor.is_substantive_goal(stripped_goal)
        and not teams.is_acceptance_query(stripped_goal)
        and not teams.is_planning_or_discussion_prompt(stripped_goal)
        and teams._has_imperative_execution_clause(stripped_goal)
    ):
        return True, 'task_delivery'
    return False, 'consultation_or_no_task'


def classify_gate_mode(team_cfg, turn_ctx):
    """Classify the final gate from objective turn evidence."""
    return explain_gate_mode(team_cfg, turn_ctx)[0]


def explain_gate_mode(team_cfg, turn_ctx) -> tuple[str, str]:
    """Choose consultation bypass, stage review, or goal closeout."""
    ctx = turn_ctx or {}
    if ctx.get('async_handoff_verified') is True:
        return 'skip', 'async_handoff_verified'
    if not teams.normalize_final_gate((team_cfg or {}).get('final_gate'))['enabled']:
        return 'skip', 'disabled'
    if ctx.get('worktree_deploy_continue_verified') is True:
        code_mutation = any(ctx.get(key) for key in ('changed_files', 'workspace_changed', 'turn_committed'))
        unverified_code = code_mutation and not (ctx.get('has_passing_verification') or ctx.get('prior_tree_verified'))
        if ctx.get('has_failure_signal') or unverified_code:
            return 'light', 'worktree_deploy_continue_guard'
        return 'skip', 'worktree_deploy_continue_verified'
    has_delivery_activity = bool(
        ctx.get('has_delivery_activity')
        or any(ctx.get(key) for key in ('executed_roles', 'changed_files', 'workspace_changed', 'turn_committed'))
    )
    post_deploy = bool(
        ctx.get('post_deploy_closeout') and not ctx.get('turn_read_only')
        and not (ctx.get('pure_query') and not has_delivery_activity)
    )
    has_task_imperative = bool(
        ctx.get('has_task_imperative')
        or ctx.get('explicit_closing_request')
        or ctx.get('heavy_delivery_request')
    )
    is_delivery, reason = is_task_delivery_turn(
        turn_user_prompt=ctx.get('turn_user_prompt') or '',
        user_goal=ctx.get('user_goal') or '',
        pure_query=bool(ctx.get('pure_query')),
        discussion_or_planning=bool(ctx.get('discussion_or_planning')),
        turn_read_only=bool(ctx.get('turn_read_only')),
        has_delivery_activity=has_delivery_activity,
        read_only_investigation_only=bool(ctx.get('read_only_investigation_only')),
        has_task_imperative=has_task_imperative,
        has_pending_plan=bool(ctx.get('has_pending_plan')),
    )
    if not is_delivery and not post_deploy:
        return 'skip', reason
    active_stars = [
        item for item in ctx.get('acceptance_items') or ()
        if item.get('kind', 'north_star') == 'north_star' and item.get('status') != 'waived'
    ]
    has_unmet_goals = ctx.get('pending_goal_messages_count', 0) > 0 or any(
        item.get('status') in ('pending', 'stale', 'failed') for item in active_stars
    )
    if (has_unmet_goals and any(ctx.get(key) for key in (
        'explicit_closing_request', 'claims_completion', 'post_deploy_closeout',
        'heavy_delivery', 'has_unbacked_heavy_claim', 'explicit_full_verification',
    ))) or (active_stars and (ctx.get('explicit_full_verification') or ctx.get('has_unbacked_heavy_claim'))):
        return 'full', 'north_star_closeout'
    if post_deploy:
        return 'light', 'post_deploy_closeout'
    return 'light', 'task_delivery'


def should_run_final_gate(team_cfg, turn_ctx):
    return classify_gate_mode(team_cfg, turn_ctx) != 'skip'


def isolated_environment(parent=None):
    env = {
        key: value for key, value in (os.environ if parent is None else parent).items()
        if not key.startswith(('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'ANTIGRAVITY_'))
        and key not in {'CLAUDECODE', 'CLAUDE_PID', 'CODEX_THREAD_ID'}
        and key not in identity.RUNNER_IDENTITY_ENV_KEYS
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
        for key in ('step_status', 'verdict'):
            value = (receipt.get('meta') or {}).get(key)
            if isinstance(value, str) and value:
                row[key] = _clip_head_tail(value, 32)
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
    prior_verified_tree_snapshot=None, gate_tier='light', compact_fallback=False, prompt_meta=None,
    goal_constraints=(), pending_goal_messages=(), current_tree_sha='',
    pre_deploy_guard=False, earlier_turn_readonly_receipts=(),
):
    req_text = str(turn_user_prompt or '').strip()
    goal_text = str(user_goal or '').strip()
    evidence = {
        'current_turn_user_request': _clip_head_tail(req_text, 2500),
    }
    if goal_text and goal_text != req_text:
        evidence['user_goal'] = _clip_head_tail(goal_text, 2500)
    bounded_confirmations = _bounded_user_confirmations(list(user_confirmations or ()))
    if bounded_confirmations:
        evidence['user_confirmations'] = bounded_confirmations
    evidence['model_final_reply'] = _clip_head_tail(str(draft or ''), 6000)
    if worktree_deploy_deferred:
        evidence['worktree_deploy_deferred'] = (
            '当前在托管 Worktree 隔离区执行，合回主干与上线部署延后至合回后执行，勿仅因未在隔离区部署而驳回。'
        )
    guidance = (
        '你是输入输出对齐核对门禁：只对比用户原始输入（`current_turn_user_request`、`user_goal`、`user_confirmations`）与 `model_final_reply`。\n'
        '严禁核查或质疑 `model_final_reply` 中的完成声明是否真在工具日志或工作区发生。\n'
        '若回复覆盖用户诉求，或诚实披露客观外部阻塞/人工前置（可标 `disclosed_blocker` 或 `needs_user_waiver`），返回 PASS。\n'
        '若回复漏做或偷换目标（如要求纯 HUAWEI 却回复 HONOR），返回 REJECT（`needs_execution`）。\n'
        '直接提问或质疑必须独立正面回应原问题。只汇报“已修完/已复测”而漏答原问题时，返回 REJECT。'
    )
    ledger_fields = ('item_key', 'text', 'status', 'requires_human')
    stars = [
        item for item in items or ()
        if item.get('kind', 'north_star') == 'north_star' and item.get('status') != 'waived'
    ]
    constraints = [
        {key: item[key] for key in ('item_key', 'text') if key in item}
        for item in goal_constraints or () if item.get('status', 'active') == 'active'
    ]
    ledger_payload = None
    if pre_deploy_guard:
        evidence.update(
            receipts=_bounded_receipts(receipts or ()),
            workspace_status=[_clip_head_tail(line, 250) for line in (workspace_status or ())[:WORKSPACE_LINES]],
            prior_verified_tree_snapshot=prior_verified_tree_snapshot,
        )
        guidance = (
            '你是部署前复核门禁。仅检查是否存在未解决的测试、QA 或审查失败，最新改码后是否缺少通过的隔离验证，'
            '以及回复是否隐瞒失败或无证宣称重操作成功。存在上述问题时返回 REJECT，标记 needs_execution，否则返回 PASS。'
            '严禁因尚未部署、部署后真机或线上验收未完成、或后续续跑尚未执行而驳回。勿审查会话总目标。'
        )
    elif gate_tier == 'full':
        ledger_fields += ('verified_tree_sha', 'evidence')
        ledger_payload = {
            'north_stars': [{key: item.get(key) for key in ledger_fields} for item in stars],
            'constraints': constraints,
            'current_tree_sha': current_tree_sha,
        }
        if pending_goal_messages:
            ledger_payload['pending_goal_messages'] = list(pending_goal_messages)
        bounded = _bounded_receipts(receipts or ())
        included = {row['seq'] for row in bounded}
        evidence.update(
            goal_ledger=ledger_payload,
            receipts=bounded,
            early_receipt_milestones=_distill_early_receipt_milestones(
                [receipt for receipt in receipts or () if receipt['seq'] not in included],
            ),
            workspace_status=[_clip_head_tail(line, 250) for line in (workspace_status or ())[:WORKSPACE_LINES]],
            prior_gate_anchors=_bounded_prior_anchors(prior_gate_anchors, stars),
            prior_verified_tree_snapshot=prior_verified_tree_snapshot,
            user_confirmations=bounded_confirmations,
        )
        guidance = (
            '你是总目标结案终验门禁。逐条核对所有未豁免总目标、生效约束和完整待入账原话。'
            '以当前版本的客观执行回执为准，历史裁决和工作区变更只能补充核对。'
            '不得仅凭主控口头自述或写入文件就标记通过。新增通过项的 evidence 必须引用支持它的回执编号'
            '（格式「回执 #123」），并写出该回执中的具体实测结果。需人工确认的条目核对用户确认。\n'
            '宣称全部完成但任一目标缺实证、未达标或违反生效约束时，返回 REJECT，'
            '问题标记 unmet_criterion 和 needs_execution。仅在回复明确说明阶段完工并列出全部剩余缺口时，'
            '可返回 PASS，在 hard_issues 中用 needs_report_fix 附上透明提醒，未实证目标不得标为 passed。'
        )
        if earlier_turn_readonly_receipts:
            evidence['earlier_turn_readonly_receipts'] = _bounded_receipts(
                earlier_turn_readonly_receipts, budget=6000, item_limit=2000,
            )
            guidance += (
                '\n改码前同轮的只读诊断和现状审计回执可核实问题归因、基线数据与外部现状，'
                '不能替代最新改码后的测试、构建或端到端验证回执。'
            )
    elif stars or constraints:
        ledger_payload = {
            'north_stars': [{key: item.get(key) for key in ledger_fields} for item in stars],
            'constraints': constraints,
        }
        evidence['active_goal_ledger'] = ledger_payload
        guidance += (
            '\n本轮只允许阶段收口，可以放行局部交付。不得清除、忽略或核销未达标总目标。'
            '如仍有 pending、stale 或 failed 总目标，回复必须明示剩余缺口，严禁宣称整体完成或完全闭环。'
        )
    prompt = guidance + '\n\n' + json.dumps(evidence, ensure_ascii=False, separators=(',', ':'))
    if len(prompt) > PROMPT_LIMIT:
        raise ValueError('终验输入超过体积上限，请缩小单次验收范围')
    if prompt_meta is not None:
        prompt_meta.update(
            guidance_chars=len(guidance),
            ledger_chars=_json_size(ledger_payload) if ledger_payload is not None else 0,
            prompt_chars=len(prompt),
            active_rule_packs=[],
            gate_tier=gate_tier,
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


def _gate_command(target, cwd, temp, prompt, *, output_schema=None):
    schema_obj = OUTPUT_SCHEMA if output_schema is None else output_schema
    host, model, effort = (target[key] for key in ('host', 'model', 'effort'))
    company_cfg = _company_review_config(target)
    channel = _validate_company_review_target(target, company_cfg) if company_cfg is not None else None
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
        schema.write_text(json.dumps(schema_obj), encoding='utf-8')
        channel = channel or _codex_gate_channel(target)
        profile, provider, wire_model = (channel[key] for key in ('codex_profile', 'model_provider', 'wire_model'))
        profile_provider = (channel['profile_info'] or {}).get('model_provider')
        if provider == 'aiden_gw':
            gateway = app_server_bridge._read_aiden_gw_config()
            if not gateway or not app_server_bridge._ensure_aiden_gateway_running(gateway):
                raise RuntimeError('Aiden 网关不可用')
            config += ['-c', 'model_provider="aiden_gw"']
        elif provider and (target.get('model_provider') or provider != profile_provider):
            config += ['-c', f'model_provider="{provider}"']
        elif not profile:
            config += ['--ignore-user-config']
        out = temp / 'verdict.json'
        return [
            codex, *(['-p', profile] if profile else []), 'exec', '--ephemeral', '-s', 'read-only', '-C', str(temp),
            *(['-m', wire_model] if wire_model else []),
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
            '--json-schema', json.dumps(schema_obj),
        ], prompt, None
    raise RuntimeError('Antigravity 门禁只通过 Gemini 桌面端执行，不使用其命令行')


APP_GATE_TITLE = 'tower-final-gate-probe'
APP_GATE_POLL_INTERVAL = 2.0
_active_app_gates = set()
_active_app_gates_lock = threading.Lock()
_DEFAULT_APP_PREAMBLE = (
    '你是独立终验门禁，只读核对，严禁修改、创建或删除任何文件，严禁执行任何会改变工作区或外部状态的命令；'
    '如需取证只可读取文件或运行只读命令（如 git diff / git status / ls / cat / rg）。'
)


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


def _app_gate_prompt(prompt, *, output_schema=None, app_title=APP_GATE_TITLE, app_preamble=''):
    schema_obj = OUTPUT_SCHEMA if output_schema is None else output_schema
    preamble = app_preamble or _DEFAULT_APP_PREAMBLE
    return (
        f'<{app_title}>\n'
        f'{preamble}\n\n'
        f'{prompt}\n\n'
        '最终只输出一个符合以下 JSON Schema 的 JSON 对象，不要输出任何其他文字或代码块标记：\n'
        f'{json.dumps(schema_obj, ensure_ascii=False)}'
    )


def _evaluate_via_antigravity_app(
    target,
    workspace,
    prompt,
    *,
    timeout,
    stop_event,
    output_schema=None,
    app_title=APP_GATE_TITLE,
    app_preamble='',
):
    """Run a read-only check as a hidden Gemini App conversation and return its parsed JSON object.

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
        'prompt': _app_gate_prompt(
            prompt,
            output_schema=output_schema,
            app_title=app_title,
            app_preamble=app_preamble,
        ),
        'model': target.get('model') or None,
        'title': app_title,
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


def run_readonly_structured_call(
    target,
    cwd,
    prompt,
    *,
    output_schema,
    app_title=APP_GATE_TITLE,
    app_preamble='',
    timeout=LIGHT_GATE_TIMEOUT,
    stop_event=None,
    lane=concurrency.LANE_PRIORITY,
    team_cfg=None,
) -> dict:
    """Invoke a headless read-only structured JSON call on codex, claude, or antigravity app."""
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError('协同任务已停止')
    company_cfg = _company_review_config(target, team_cfg)
    if company_cfg is not None:
        if target.get('company_channel_unavailable'):
            raise RuntimeError(target['company_channel_unavailable'])
        _validate_company_review_target(target, company_cfg)
        target = dict(target, _company_review_config=company_cfg)
    effective_lane = concurrency.normalize_lane(lane, default=concurrency.LANE_PRIORITY)
    with tempfile.TemporaryDirectory(prefix='tower-final-gate-') as tmp:
        temp = Path(tmp)
        workspace = os.fspath(cwd) if cwd and os.path.isdir(cwd) else tmp
        if target['host'] == 'antigravity':
            try:
                with concurrency.slot(
                    'antigravity', lane=effective_lane, cancel_event=stop_event, timeout=timeout,
                ):
                    if (
                        (output_schema is None or output_schema is OUTPUT_SCHEMA)
                        and app_title == APP_GATE_TITLE
                        and not app_preamble
                    ):
                        return _evaluate_via_antigravity_app(
                            target, workspace, prompt, timeout=timeout, stop_event=stop_event,
                        )
                    return _evaluate_via_antigravity_app(
                        target,
                        workspace,
                        prompt,
                        timeout=timeout,
                        stop_event=stop_event,
                        output_schema=output_schema,
                        app_title=app_title,
                        app_preamble=app_preamble,
                    )
            except concurrency.SlotTimeoutError as exc:
                raise GateTimeoutError('gemini-app-final-gate', timeout, stderr_tail=str(exc)) from exc
        if output_schema is None or output_schema is OUTPUT_SCHEMA:
            command, stdin, output = _gate_command(target, workspace, temp, prompt)
        else:
            command, stdin, output = _gate_command(
                target, workspace, temp, prompt, output_schema=output_schema,
            )
        process_cwd = workspace if target['host'] == 'claude' else tmp
        if target['host'] == 'codex':
            try:
                with concurrency.slot(
                    'codex_exec', lane=effective_lane, cancel_event=stop_event, timeout=timeout,
                ):
                    stdout = _run_process(
                        command,
                        cwd=process_cwd,
                        env=isolated_environment(),
                        prompt=stdin,
                        timeout=timeout,
                        stop_event=stop_event,
                    )
            except concurrency.SlotTimeoutError as exc:
                raise GateTimeoutError(command[0], timeout, stderr_tail=str(exc)) from exc
        else:
            stdout = _run_process(
                command,
                cwd=process_cwd,
                env=isolated_environment(),
                prompt=stdin,
                timeout=timeout,
                stop_event=stop_event,
            )
        return json.loads(output.read_text(encoding='utf-8')) if output else _claude_result(stdout)


def _resolve_timeout_fallback(target, *, cwd='', coordinator_host=None, team_cfg=None):
    if _company_review_config(target, team_cfg) is not None:
        return None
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
    goal_constraints=(),
    pending_goal_messages=(),
    current_tree_sha='',
    gate_tier=None,
    timeout=None,
    coordinator_host=None,
    allow_fallback=True,
    diagnostics=None,
    stop_event=None,
    team_cfg=None,
    pre_deploy_guard=False,
    earlier_turn_readonly_receipts=(),
):
    """Return a strict verdict and optionally collect diagnostics outside its schema."""
    started = time.monotonic()
    effective_tier = gate_tier or target.get('gate_tier') or 'light'
    effective_timeout = timeout if timeout is not None else (
        LIGHT_GATE_TIMEOUT if effective_tier == 'light' else FULL_GATE_TIMEOUT
    )
    target = {**target, 'gate_tier': effective_tier}
    company_cfg = _company_review_config(target, team_cfg)
    if company_cfg is not None:
        allow_fallback = False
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
        prompt = _build_prompt(
            user_goal, items, receipts, workspace_status, draft,
            turn_user_prompt=turn_user_prompt, user_confirmations=user_confirmations,
            prior_gate_anchors=prior_gate_anchors, worktree_deploy_deferred=worktree_deploy_deferred,
            worktree_context=worktree_context, prior_verified_tree_snapshot=prior_verified_tree_snapshot,
            gate_tier=effective_tier, compact_fallback=attempt_target.get('compact_fallback', False),
            goal_constraints=goal_constraints, pending_goal_messages=pending_goal_messages,
            current_tree_sha=current_tree_sha,
            pre_deploy_guard=pre_deploy_guard,
            earlier_turn_readonly_receipts=earlier_turn_readonly_receipts,
            prompt_meta=prompt_meta,
        )
        value = run_readonly_structured_call(
            attempt_target,
            cwd,
            prompt,
            output_schema=OUTPUT_SCHEMA,
            app_title=APP_GATE_TITLE,
            timeout=attempt_timeout,
            stop_event=stop_event,
            **({'team_cfg': company_cfg} if company_cfg is not None else {}),
        )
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
                    and not isinstance(exc, ValueError)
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
