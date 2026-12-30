"""Deterministic entry, quality-gate and prompt-lifecycle policies.

This layer neither executes workers nor depends on a host adapter. Risk classifiers
are injectable so alternate frontends can reuse the contracts independently.
"""
from pathlib import PurePosixPath
import re

COLD_RULES_CHAR_BUDGET = 1200
_COLD_RULES = '''用 MCP 控制面派单、回执与发布契约；明确副作用与幂等键，重启先查回执。
多步依赖链用 id+depends_on 一次打包，下游自动收上游精准交接，前置失败取消下游。
编码工单在契约与文件边界内定向测→修错/补断言→复跑全绿；契约锁定后可用 handoff_steward 下交执行与常规全绿收口。
并发写须声明无重叠范围；只读审查凭契约与回执判断，禁派写或受限命令。
契约定稿后独立分支并行、返修局部闭环；界面优先命令行自动出图再独立审查。
常规改动定向自测达标即收口，大改/高敏自动非阻塞后台审查（仅实锤 P0/P1 拦回）；仅用户明令或高危并发安全核心大改才主路径派同步审查。'''
assert len(_COLD_RULES) <= COLD_RULES_CHAR_BUDGET


def _risk(changed_files, risk_classifier=None):
    if risk_classifier is not None:
        return bool(risk_classifier(changed_files))
    try:
        from tatai.core import team_policy
    except (ImportError, TypeError):
        # Legacy policy imports a host bridge with Python >=3.10 annotations.
        # The standalone 3.9 control plane retains conservative risk detection.
        pattern = (r'(?:^|[^a-z0-9])(?:auth(?:entication|orization)?|authn|authz|oauth2?|sso|'
                   r'login|logout|signin|signup|passwords?|tokens?|jwt|permissions?|rbac|acl|'
                   r'polic(?:y|ies)|security|crypto|encrypt\w*|secrets?|credentials?|sandbox|'
                   r'hook[-_]bridge|pay|payments?|billing|checkout|wallets?|refunds?|invoices?|'
                   r'pricing|subscriptions?|orders?|team[-_]orchestrator|final[-_]gate|guards?|'
                   r'state[-_]?machines?|fsm|migrations?|schemas?|install[-_]app|build[-_]release|'
                   r'deploy\w*|releases?|rollbacks?|dockerfile|docker[-_]compose|k8s|helm|'
                   r'terraform|\.github|workflows?)(?:$|[^a-z0-9])')
        for path in _production_files(changed_files):
            words = re.sub(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', '_', path).lower()
            if re.search(pattern, words):
                return True
        return False
    return (team_policy.has_high_risk_changed_files(changed_files)
            or team_policy.has_sensitive_changes(changed_files))


def _production_files(changed_files):
    """Unknown/config paths are production, never silently exempted."""
    result = []
    for raw in changed_files or ():
        path = str(raw).replace('\\', '/').strip()
        if path.endswith(' (已删除/还原)'):
            path = path[:-len(' (已删除/还原)')]
        parts = PurePosixPath(path).parts
        name = parts[-1] if parts else ''
        lower = name.lower()
        exempt = (lower.endswith(('.md', '.markdown', '.txt', '.rst', '.adoc', '.mdx',
                                  '.css', '.scss', '.less'))
                  or any(p.lower() in ('tests', '__tests__') for p in parts[:-1])
                  or (lower.startswith('test_') and lower.endswith('.py'))
                  or any(marker in lower for marker in ('.test.', '.spec.'))
                  or lower.endswith(('_test.go', '_test.rs', '_test.py'))
                  or name.endswith(('Test.java', 'Test.kt', 'Tests.swift')))
        if path and not exempt:
            result.append(path)
    return list(dict.fromkeys(result))


def classify_entry_route(prompt='', *, explicit_role_id=None, has_active_spec=False,
                         changed_files=(), requires_heavy_ops=False, explicit_review=False,
                         risk_classifier=None):
    """Honor explicit routing; complex entries skip the redundant escalation hop."""
    if explicit_role_id:
        return {'route': 'fast_track', 'reason': 'explicit_role_selected',
                'skip_escalation_hop': True}
    if has_active_spec:
        return {'route': 'architect_orchestration', 'reason': 'active_spec',
                'skip_escalation_hop': True}
    files = list(changed_files or ())
    reason = ''
    if requires_heavy_ops:
        reason = 'heavy_operations'
    elif explicit_review:
        reason = 'explicit_review'
    elif _risk(files, risk_classifier):
        reason = 'high_risk_changes'
    elif len(_production_files(files)) >= 5:
        reason = 'cross_module_change'
    elif any(word in str(prompt).lower() for word in
             ('重构', '架构', '多模块', '跨模块', '并行开发', 'refactor', 'architecture', 'cross-module')):
        reason = 'complex_request'
    return {'route': 'architect_orchestration' if reason else 'fast_track',
            'reason': reason or 'bounded_task', 'skip_escalation_hop': bool(reason)}


def should_promote_mid_run(changed_files, *, failure_count=0, touched_high_risk=False,
                           risk_classifier=None):
    files = list(changed_files or ())
    if touched_high_risk or _risk(files, risk_classifier):
        return True, 'high_risk_changes'
    if len(_production_files(files)) >= 5:
        return True, 'cross_module_change'
    if failure_count >= 2:
        return True, 'repeated_verification_failure'
    return False, 'bounded_task'


def classify_review_tier(changed_files=(), *, explicit_review=False,
                         auto_merge_or_deploy_planned=False, force_sync_blocking=False,
                         risk_classifier=None):
    files = list(changed_files or ())
    production = _production_files(files)
    if explicit_review or force_sync_blocking:
        return 'sync_blocking'
    return 'async_gated_merge' if production else 'fast_path_exempt'


def delivery_gate(review_tier, *, verification_passed, review_verdict=None):
    """Only a CLEAN review releases a pending review for merge/deploy."""
    if review_tier not in ('sync_blocking', 'async_gated_merge', 'fast_path_exempt'):
        raise ValueError('Unknown review tier')
    clean = review_verdict == 'CLEAN'
    revised = review_verdict is not None and review_verdict != 'CLEAN'
    allowed = verification_passed and not revised and (clean or review_tier == 'fast_path_exempt')
    preview = verification_passed and not revised and review_tier == 'async_gated_merge' and not clean
    return {'status': 'ready' if allowed else 'preview_pending_review' if preview else 'blocked',
            'can_deliver_preview': bool(allowed or preview), 'can_auto_merge': bool(allowed),
            'can_deploy': bool(allowed)}


def _check_nonneg_int(value, label):
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(label + ' must be nonnegative integers')


def build_lifecycle_context(*, is_cold_session=False, session_rotated=False, compaction_count=0,
                            last_injected_compaction_count=0, rules_version='1',
                            last_injected_rules_version='1', incremental_ledger='',
                            goal_delta='', spec_delta='', blackboard_text='',
                            blackboard_version=0, last_injected_blackboard_version=0):
    _check_nonneg_int(compaction_count, 'Compaction watermarks')
    _check_nonneg_int(last_injected_compaction_count, 'Compaction watermarks')
    _check_nonneg_int(blackboard_version, 'Blackboard watermarks')
    _check_nonneg_int(last_injected_blackboard_version, 'Blackboard watermarks')
    inject = (is_cold_session or session_rotated
              or compaction_count > last_injected_compaction_count
              or rules_version != last_injected_rules_version)
    bb_clean = str(blackboard_text or '').strip()
    bb_trigger = (is_cold_session or session_rotated
                  or compaction_count > last_injected_compaction_count
                  or blackboard_version > last_injected_blackboard_version)
    inject_bb = bool(bb_clean) and bb_trigger
    static = _COLD_RULES if inject else ''
    assert len(static) <= COLD_RULES_CHAR_BUDGET
    injected_bb = bb_clean if inject_bb else ''
    return {'static_rules': static,
            'incremental_context': '\n'.join(str(item) for item in
                                            (injected_bb, incremental_ledger, goal_delta, spec_delta) if item),
            'blackboard_context': injected_bb,
            'last_injected_compaction_count': compaction_count if inject else last_injected_compaction_count,
            'last_injected_rules_version': rules_version if inject else last_injected_rules_version,
            'last_injected_blackboard_version': (blackboard_version if inject_bb
                                                 else last_injected_blackboard_version),
            'rules_injected': bool(inject),
            'blackboard_injected': bool(inject_bb)}
