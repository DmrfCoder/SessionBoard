"""Bounded, host-neutral evidence handoffs and fail-closed delegation decisions."""
import json
import os
import posixpath
import tempfile
import uuid
from . import steward_contract
from .contracts import TaskNode
from .verify_match import equivalent_test_command
from .context_store import extract_blackboard_contract
from tatai.core import turn_triggers, worktree_guard

_CONTROL = '<' + 'tower-'


def _text(result):
    return str(result.get('clean_reply') or result.get('raw_reply') or result.get('summary') or '')


def _role_label(role):
    return '@' + str(role.get('mention') or role.get('id') or '') + ' ' + str(role.get('name') or '')


def _result_failed(result, *, allow_audit_artifacts=False):
    meta = result.get('reply_meta') or {}
    writes = [*(result.get('changed_files') or []), *(meta.get('changed_files') or [])]
    if allow_audit_artifacts:
        writes = [p for p in writes if not isinstance(p, str) or not posixpath.normpath(p).startswith('.ui-audit/')]
    return bool(meta.get('worker_error') or result.get('worker_error') or result.get('error')
                or result.get('probe_error') or writes or meta.get('step_status') in ('failed', 'blocked', 'canceled')
                or result.get('status') in ('failed', 'blocked', 'canceled')
                or str(result.get('verdict') or meta.get('verdict') or '').upper() in ('REVISE', 'ALERT'))


def build_dag_upstream_handoff_block(dep_ids, sub_results, deflected_ids, item_map, *, max_per_dep=1200, max_total=3200):
    blocks = []
    for dep in dep_ids:
        item = item_map.get(dep)
        label = item[0] if isinstance(item, tuple) else dep
        raw = sub_results.get(dep)
        if dep in deflected_ids:
            block = f'节点 {label} ({dep})：上游同步审查已转轨异步审查，非已通过。'
        elif raw:
            if isinstance(raw, tuple):
                role, _, _, label, result = raw
            else:
                role, result = raw.get('role', {}), raw.get('result', raw)
            meta = result.get('reply_meta') or {}
            status = meta.get('step_status') or result.get('status') or ('failed' if meta.get('worker_error') else 'ok')
            files = result.get('changed_files') or meta.get('changed_files') or []
            verdict = result.get('verdict') or meta.get('verdict') or ''
            block = (f'节点 {label} | {_role_label(role)} | 状态 {status} | 评审 {verdict}\n'
                     f'node_id={dep}；按需用 tower_read_context(kind="node_receipt", node_id="{dep}") 取全文。\n'
                     f'变更文件：{", ".join(map(str, files[:20])) or "无"}\n上游原始回执：{_text(result)}')
        else:
            block = f'节点 {label} ({dep})：缺少上游回执，禁止推测成功。'
        blocks.append(block[:max(0, max_per_dep)])
    return ('【直接上游精准交接】\n' + '\n\n'.join(blocks))[:max(0, max_total)] if blocks else ''


def build_watch_inspector_prompt(base_instruction, saved_controller_role):
    return (f'{base_instruction}\n\n只读巡检；原决策主控 {_role_label(saved_controller_role)}。'
            '严禁改文件/配置/重复提交作业。明确仍正常等待且无异常时，仅输出 '
            f'{_CONTROL}watch-still-waiting summary="客观进度" />。'
            '已完成、出错、停滞、缺工具权限或无法判定时，禁止 still-waiting，保留原始发现并附 '
            f'{_CONTROL}watch-escalate reason="原因" />。')


def evaluate_watch_inspector_result(inspector_res, *, unexpected_writes=()):
    if not isinstance(inspector_res, dict):
        return 'escalate', '巡检无有效回执'
    text = _text(inspector_res)
    meta = inspector_res.get('reply_meta') or {}
    control_text = '\n'.join((text, str(inspector_res.get('raw_reply') or ''),
                               str(meta.get('_worktree_merge_control') or ''), str(meta.get('_worktree_deploy_control') or '')))
    parsed = turn_triggers.parse_watch_control_tags(control_text)
    unsafe = any(_CONTROL + tag in control_text.lower() for tag in (
        'watch-escalate', 'deploy', 'merge', 'post-deploy', 'checkpoint', 'design-confirm', 'confirm', 'question',
        'delegate', 'async-handoff', 'probe', 'spec', 'wait', 'handoff', 'cancel', 'worktree'))
    if (not _result_failed(inspector_res) and not unexpected_writes and not unsafe
            and not inspector_res.get('control_intents') and not inspector_res.get('delegations')
            and not inspector_res.get('delegation_diagnostics') and not inspector_res.get('blocked_escalations')
            and not inspector_res.get('design_confirm_requested') and not inspector_res.get('async_handoff')
            and not meta.get('worker_error') and parsed['still_waiting'] and not parsed['done']):
        return 'quiet_noop', parsed['summary']
    return 'escalate', str(meta.get('error') or inspector_res.get('error') or
                           (meta.get('worker_error') if isinstance(meta.get('worker_error'), str) else '') or
                           ('巡检出现意外文件改动' if unexpected_writes else '状态变化、异常或无法安全判定'))[:400]


def build_watch_escalation_prompt(base_instruction, inspector_role, inspector_res, reason):
    return (f'{base_instruction}\n\n巡检员 {_role_label(inspector_role)} 已停止轻量巡检，请原主控决策。'
            f'升级原因：{reason}\n原始发现：{_text(inspector_res)[:3200]}')


def resolve_post_deploy_verify_nodes(post_verify, cur_roles, team_cfg):
    try:
        items = worktree_guard._normalize_post_deploy_verify(json.dumps(post_verify, ensure_ascii=False))
    except (TypeError, ValueError):
        return [], '后置验收链格式或依赖关系无效'
    roles = [r for r in cur_roles if r.get('enabled', True) and not r.get('manual_only')]
    policy = team_cfg.get('channel_policy') or {}
    if policy.get('mode') == 'company_only':
        providers = policy.get('allowed_providers') or []
        profiles = policy.get('allowed_profiles') or []
        roles = [r for r in roles if (r.get('model_provider') or str(r.get('model') or '').partition('/')[0]) in providers
                 or r.get('codex_profile') in profiles]
    nodes = []
    for item in items:
        key, mode = item.get('to'), item['mode']
        if key:
            target = next((r for r in roles if key in (r.get('id'), r.get('mention'), r.get('name'))), None)
        else:
            candidates = [r for r in roles if mode != 'ops' or r.get('permission_mode') != 'read_only']
            candidates.sort(key=lambda r: (0 if r.get('action_mode') == mode else 1,
                                           0 if bool(r.get('review_gate')) == (mode == 'review') else 1,
                                           1 if r.get('can_delegate') else 0))
            target = candidates[0] if candidates else None
        if target is None:
            return [], f'验收节点 {item["id"]} 无合法目标角色'
        nodes.append(dict(item, role=dict(target, action_mode=mode,
                    permission_mode='standard' if mode == 'ops' else 'read_only')))
    return nodes, ''


def build_post_deploy_verify_report_prompt(base_instruction, node_receipts, *, all_green, skipped_labels=()):
    blocks = [str(base_instruction), '后置验收链全绿。仅凭原始回执汇报收口，禁重复验收或派单。'
              if all_green else '后置验收链未通过，请原发起主控处理失败，禁止宣称部署完成。']
    for receipt in node_receipts:
        result = receipt.get('result', receipt)
        blocks.append(f'节点 {receipt.get("id", "")} | {_role_label(receipt.get("role", {}))}\n'
                      f'原始回执/截图/失败证据：{_text(result)}\n元数据：{json.dumps(result.get("reply_meta") or {}, ensure_ascii=False, default=str)}')
    if skipped_labels:
        blocks.append('已取消/跳过：' + ', '.join(map(str, skipped_labels)))
    return '\n\n'.join(blocks)


def _path(value, *, workspace_roots=(), allow_external=False):
    return steward_contract.canonical_boundary_path(
        value, workspace_roots=workspace_roots, allow_external=allow_external,
        realpath_fn=os.path.realpath)[1]


def _is_ephemeral_boundary_path(raw, workspace_roots=()):
    value = str(raw).strip().strip('`"\'').removesuffix(' (已删除/还原)').strip().strip('`"\'')
    if not value or '\0' in value or '\\' in value or '..' in value.split('/'):
        return False
    artifacts = {'.ui-audit', 'doc-fetch-resources', '.pytest_cache', '__pycache__',
                 '.mypy_cache', '.ruff_cache', '.cache', '.tmp'}
    if os.path.isabs(value):
        # A repository in a temporary worktree is still production source. Resolve
        # its identity before granting any system-temp exemption; symlink escapes
        # from a declared workspace must not acquire an exemption either.
        target = os.path.realpath(value)
        for root in workspace_roots:
            if not root:
                continue
            base = os.path.realpath(root)
            lexical_base = os.path.abspath(root)
            in_root = os.path.commonpath((base, target)) == base
            lexical_root = os.path.commonpath((lexical_base, os.path.abspath(value))) == lexical_base
            if in_root:
                value = os.path.relpath(target, base).replace(os.sep, '/')
                break
            if lexical_root:
                return False
        else:
            temporary = ('/tmp', '/private/tmp', '/var/tmp', '/private/var/tmp',
                         '/var/folders', '/private/var/folders', '/dev/shm', tempfile.gettempdir())
            bases = {os.path.normpath(r) for r in temporary} | {os.path.realpath(r) for r in temporary}
            return (any(os.path.commonpath((r, os.path.abspath(value))) == r for r in bases)
                    and any(os.path.commonpath((r, target)) == r for r in bases))
    return bool(artifacts.intersection(value.split('/')) or value.endswith('.pyc'))


def _normalize_contract(payload, *, workspace_roots=()):
    contract = dict(file_boundaries=[], verify_commands=[])
    if not isinstance(payload, dict):
        return contract
    pending = [payload]
    fields = {'file_boundaries': ('file_boundaries', 'files', 'scope', 'scope_paths'),
              'verify_commands': ('verify_commands', 'verify_cmd')}
    while pending:
        item = pending.pop(0)
        if not isinstance(item, dict):
            continue
        for key, aliases in fields.items():
            for alias in aliases:
                values = item.get(alias)
                if isinstance(values, str):
                    values = values.split(',' if key == 'file_boundaries' else ';;')
                if not isinstance(values, (list, tuple)):
                    continue
                for value in values:
                    if not isinstance(value, str):
                        continue
                    cleaned = (_path(value, workspace_roots=workspace_roots, allow_external=True) if key == 'file_boundaries'
                               else value.strip().strip('`').strip())
                    if cleaned and cleaned not in contract[key]:
                        contract[key].append(cleaned)
        for name in ('slices', 'milestones'):
            children = item.get(name)
            if isinstance(children, dict):
                pending.append(children)
                children = list(children.values())
            if isinstance(children, list):
                for child in children:
                    pending.extend(child if isinstance(child, list) else [child])
    return contract


def _json_spec_payload(spec_text):
    try:
        payload = json.loads(spec_text)
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        return payload
    # Scan fenced blocks, ignoring malformed blocks instead of guessing prose.
    offset = 0
    while (start := spec_text.find('```', offset)) >= 0:
        newline = spec_text.find('\n', start + 3)
        if newline < 0:
            break
        end = spec_text.find('```', newline + 1)
        if end < 0:
            break
        if spec_text[start + 3:newline].strip().lower() == 'json':
            try:
                payload = json.loads(spec_text[newline + 1:end])
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                return payload
        offset = end + 3
    return None


def _contract_heading(line):
    cleaned = line.strip().lstrip('#*_ -').strip()
    title, separator, rest = cleaned.replace('：', ':', 1).partition(':')
    title = title.strip().strip('*_ ').strip()
    title = title.partition('（')[0].partition('(')[0].strip().strip('*_ ').strip().lower()
    names = {'file_boundaries': ('文件边界', '改动边界', '修改边界', '边界', 'file_boundaries', 'file boundaries'),
             'verify_commands': ('验收命令', '验证命令', '必测命令', '测试命令', 'verify_commands')}
    for key, aliases in names.items():
        if title in aliases:
            inline = rest.strip() if separator else ''
            for marker in ('**', '__'):
                if inline.startswith(marker):
                    inline = inline[len(marker):].strip()
                if inline.endswith(marker):
                    inline = inline[:-len(marker)].strip()
            return key, inline
    return '', ''


def _contract_list_text(text, *, paths=False):
    """Remove list labels without interpreting colons inside paths or commands."""
    text = text.lstrip('-*• ').strip()
    if text[:1].isdigit() and '. ' in text:
        number, _, remainder = text.partition('. ')
        text = remainder if number.isdigit() else text
    before, colon, after = text.replace('：', ':', 1).partition(':')
    if colon:
        if paths:
            text = before if any(mark in before for mark in ('`', '/', '.')) else after
        elif ('`' not in before and before.strip() and not before.strip()[:1].isascii()) or before.lower().startswith(('slice ', 'stage ', 'final ')):
            text = after
    return text.strip()


def _quoted_contract_value(text):
    text = text.strip()
    if text.startswith('`'):
        end = text.find('`', 1)
        if end >= 0:
            return text[1:end].strip()
    return text


def extract_spec_contract(spec_text, *, workspace_roots=()):
    contract = dict(file_boundaries=[], verify_commands=[])
    if not isinstance(spec_text, str):
        return contract
    payload = _json_spec_payload(spec_text)
    if payload is not None:
        return _normalize_contract(payload, workspace_roots=workspace_roots)
    section, fenced = '', False
    for line in spec_text.splitlines():
        stripped = line.strip()
        heading, inline = _contract_heading(line)
        if heading:
            section, stripped = heading, inline
        elif stripped.startswith('```'):
            fenced = not fenced
            continue
        elif (stripped.startswith(('#', _CONTROL, '</tower-'))
              or (not fenced and not line[:1].isspace() and not stripped.startswith(('-', '*', '•'))
                  and stripped.endswith(('：', ':')))
              or (not fenced and not line[:1].isspace() and stripped.startswith(('**', '__'))
                  and stripped.endswith(('**', '__')))):
            section = ''
        if not section or not stripped:
            continue
        if stripped.endswith(('：', ':')):
            continue  # A list subheading keeps the named section open.
        text = _contract_list_text(stripped, paths=section == 'file_boundaries')
        if section == 'verify_commands':
            command = _quoted_contract_value(text)
            if command:
                contract[section].append(command)
        else:
            # Only explicit path lists in named sections, never prose guesses.
            for part in text.replace('，', ',').replace('、', ',').split(','):
                candidate = _quoted_contract_value(part)
                if not any(ch.isspace() for ch in candidate) and ('/' in candidate or '.' in candidate or (candidate.isascii() and candidate.replace('-', '_').isidentifier())):
                    path = _path(candidate, workspace_roots=workspace_roots, allow_external=True)
                    if path:
                        contract[section].append(path)
    return {key: list(dict.fromkeys(values)) for key, values in contract.items()}


def resolve_steward_contract(*, locked_spec='', published_spec=None, blackboard=None,
                             wave_file_boundaries=(), wave_verify_commands=(), cwd=None,
                             workspace_roots=()) -> tuple[dict, str]:
    roots = tuple(dict.fromkeys(r for r in (cwd, *workspace_roots) if r))
    contract, sources = dict(file_boundaries=[], verify_commands=[]), []
    published = published_spec if isinstance(published_spec, dict) else {}
    if isinstance(published.get('spec'), dict):
        published = published['spec']
    board = blackboard if isinstance(blackboard, dict) else {}
    candidates = [('published_spec', _normalize_contract(published, workspace_roots=roots)),
                  ('locked_spec', extract_spec_contract(locked_spec, workspace_roots=roots)),
                  ('blackboard', _normalize_contract(extract_blackboard_contract(board), workspace_roots=roots))]
    for key in ('spec_text', 'contract'):
        candidates.append(('blackboard', extract_spec_contract(board.get(key), workspace_roots=roots)))
    candidates.append(('wave_delegations', _normalize_contract(
        dict(file_boundaries=wave_file_boundaries, verify_commands=wave_verify_commands), workspace_roots=roots)))
    for source, candidate in candidates:
        contributed = False
        for key, values in candidate.items():
            if values and not contract[key]:
                contract[key] = list(values)
                contributed = True
        if contributed and source not in sources:
            sources.append(source)
    return contract, '+'.join(sources) if sources else 'none'


_is_test_boundary = steward_contract.is_test_boundary

def detect_steward_boundary_violation(changed_files, file_boundaries, *, cwd=None, workspace_roots=()):
    if not file_boundaries:
        return []
    roots = tuple(dict.fromkeys(r for r in (cwd, *workspace_roots) if r))
    canonical = lambda p: steward_contract.canonical_boundary_path(
        p, workspace_roots=roots, allow_external=True, realpath_fn=os.path.realpath)
    boundaries = [canonical(p) for p in file_boundaries]
    violations = []
    for raw in changed_files:
        kind, path = canonical(raw)
        # Resolve workspace-relative observations too: a symlink must not gain
        # a test/cache exemption merely because its spelling is relative.
        if kind == 'rel' and roots:
            kind, path = canonical(os.path.join(roots[0], path))
        relative_escape = kind == 'ext' and not os.path.isabs(str(raw))
        if kind and not relative_escape and _is_ephemeral_boundary_path(raw, workspace_roots=roots):
            continue
        if kind == 'rel' and _is_test_boundary(path):
            continue
        if not any(steward_contract.boundary_path_matches(kind, path, *b) for b in boundaries):
            violations.append(raw)
    return violations


def build_steward_handoff_prompt(brief, senior_role, locked_spec, contract, handoff_id=''):
    return (f'{brief}\n\n执行领班授权，发起主控 {_role_label(senior_role)}；handoff_id={handoff_id}。'
            '仅在锁定契约与文件边界内推进修测、等待部署及全绿收口。越界、连续失败或需改方案立即升级原主控。'
            '先执行 verify_commands 全部命令，再调用 tower_submit_result(status="ok", summary="...", '
            'verifications=[...])，逐条提交真实 command/exit_code 回执；失败、越界或契约矛盾时提交 '
            'status="failed" 或 "blocked" 交回原主控。提交后再输出大白话结单或部署标签。'
            '若验收全绿但仍有后续波次、边界外改动或需主控决策收口，提交 '
            'tower_submit_result(status="ok", return_to_coordinator=True, ...) 交回原主控，禁止未交付直接结束回合。'
            f'\n锁定契约：{locked_spec}\n明确边界与验收：{json.dumps(contract, ensure_ascii=False)}')


def build_steward_re_escalation_prompt(reason, steward_role, detail, handoff_id=''):
    return (f'执行领班 {_role_label(steward_role)} 授权已撤销，handoff_id={handoff_id}。'
            f'请原高级主控裁决；原因：{reason}\n原始证据：{detail}')


def build_chunk_escalation_prompt(reason, controller_role, detail):
    return (f'当前主控 {_role_label(controller_role)} 收到编码块契约异常，请高级主控裁决；'
            f'原因：{reason}\n原始证据：{detail}')


def evaluate_auto_handoff_steward(*, team_cfg, current_role_id, coord_id, steward_active,
                                  steward_handoffs, locked_spec, wave_code_count, wave_failed,
                                  merge_failed, unanswered_followups, cancel_tasks,
                                  design_confirm_requested, turn_read_only, has_blocking_review,
                                  published_spec=None, blackboard=None, wave_file_boundaries=(),
                                  wave_verify_commands=(), covered_paths=None, cwd=None,
                                  workspace_roots=()) -> dict:
    contract, spec_source = resolve_steward_contract(
        locked_spec=locked_spec, published_spec=published_spec, blackboard=blackboard,
        wave_file_boundaries=wave_file_boundaries, wave_verify_commands=wave_verify_commands,
        cwd=cwd, workspace_roots=workspace_roots)
    roots = tuple(dict.fromkeys(r for r in (cwd, *workspace_roots) if r))
    uncovered = []
    if covered_paths is not None:
        for boundary in contract['file_boundaries']:
            kind, path = steward_contract.canonical_boundary_path(
                boundary, workspace_roots=roots, allow_external=True, realpath_fn=os.path.realpath)
            if kind == 'rel' and _is_test_boundary(path):
                continue
            options = dict(workspace_roots=roots, allow_external=True, realpath_fn=os.path.realpath)
            if not (steward_contract.path_covered_by_boundaries(boundary, covered_paths, **options)
                    or any(steward_contract.path_covered_by_boundaries(
                        p, [boundary], **options) for p in covered_paths)):
                uncovered.append(boundary)
    gates = (
        (team_cfg.get('mode') != 'dynamic', 'not_dynamic'),
        (team_cfg.get('auto_steward_handoff', True) is False, 'auto_handoff_disabled'),
        (team_cfg.get('execution_steward_enabled') is False, 'steward_disabled'),
        (not coord_id or current_role_id != coord_id, 'not_senior_controller'),
        (bool(steward_active), 'steward_active'),
        (bool(steward_handoffs), 'already_handed_off'),
        (not contract['file_boundaries'], 'missing_file_boundaries'),
        (not any(command.strip() for command in contract['verify_commands']), 'missing_verify_commands'),
        (wave_code_count < 1, 'no_code_wave'),
        (bool(wave_failed), 'wave_failed'),
        (bool(merge_failed), 'merge_failed'),
        (bool(unanswered_followups), 'unanswered_followups'),
        (bool(cancel_tasks), 'canceled_tasks'),
        (bool(design_confirm_requested), 'design_confirmation_pending'),
        (bool(turn_read_only), 'read_only_turn'),
        (bool(has_blocking_review), 'blocking_review'),
    )
    blocking = [reason for blocked, reason in gates if blocked]
    locked_payload = _json_spec_payload(locked_spec) if isinstance(locked_spec, str) else None
    if steward_contract.spec_looks_like_json(locked_spec) and locked_payload is None:
        blocking.append('unparseable_locked_spec')
    board = blackboard if isinstance(blackboard, dict) else {}
    candidates = [published_spec, locked_payload, board]
    for key in ('spec_text', 'contract'):
        value = board.get(key)
        candidates.append(_json_spec_payload(value) if isinstance(value, str) else value)
    if any(steward_contract.spec_has_pending_waves(value) for value in candidates):
        blocking.append('pending_waves_remaining')
    if uncovered:
        blocking.append('incomplete_spec_boundaries')
    return dict(allowed=not blocking, reason=blocking[0] if blocking else '',
                blocking_reasons=blocking, contract=contract, spec_source=spec_source,
                uncovered_boundaries=uncovered)


def can_auto_handoff_steward(*, team_cfg, current_role_id, coord_id, steward_active,
                             steward_handoffs, locked_spec, wave_code_count, wave_failed,
                             merge_failed, unanswered_followups, cancel_tasks,
                             design_confirm_requested, turn_read_only, has_blocking_review,
                             published_spec=None, blackboard=None, wave_file_boundaries=(),
                             wave_verify_commands=(), covered_paths=None, cwd=None,
                             workspace_roots=()) -> tuple[bool, str, dict]:
    result = evaluate_auto_handoff_steward(
        team_cfg=team_cfg, current_role_id=current_role_id, coord_id=coord_id,
        steward_active=steward_active, steward_handoffs=steward_handoffs,
        locked_spec=locked_spec, wave_code_count=wave_code_count, wave_failed=wave_failed,
        merge_failed=merge_failed, unanswered_followups=unanswered_followups,
        cancel_tasks=cancel_tasks, design_confirm_requested=design_confirm_requested,
        turn_read_only=turn_read_only, has_blocking_review=has_blocking_review,
        published_spec=published_spec, blackboard=blackboard, wave_file_boundaries=wave_file_boundaries,
        wave_verify_commands=wave_verify_commands, covered_paths=covered_paths, cwd=cwd,
        workspace_roots=workspace_roots)
    return result['allowed'], result['reason'], result['contract']


def build_chunk_self_repair_prompt(brief, failure_detail, *, repair_round, max_rounds,
                                   file_boundaries=()) -> str:
    if (not isinstance(repair_round, int) or isinstance(repair_round, bool)
            or not isinstance(max_rounds, int) or isinstance(max_rounds, bool)
            or not 1 <= repair_round <= max_rounds <= 2):
        raise ValueError('自修轮数必须满足 1 <= repair_round <= max_rounds <= 2')
    return (f'{brief}\n\n块内有界自修：第 {repair_round}/{max_rounds} 轮。'
            f'\n失败证据摘要：{str(failure_detail)[:2400]}'
            f'\n严守文件边界：{json.dumps(list(file_boundaries), ensure_ascii=False)}。'
            '只修本块错误并复跑原定验收；禁止弱化断言、跳过测试或降低验收标准。'
            '遇到上游契约矛盾或需要越界时立即声明阻塞，回升原高级主控；预算耗尽不得继续自修。')


def normalize_project_post_deploy_verify(steps) -> tuple[list[dict], str]:
    if not isinstance(steps, list) or len(steps) > 6:
        return [], '项目默认验收链必须为列表，最多 6 步'
    items = []
    for index, item in enumerate(steps, 1):
        if not isinstance(item, dict):
            return [], f'验收步骤 {index} 必须为对象'
        if item.get('mode') not in ('research', 'review'):
            return [], f'验收步骤 {index} 仅允许 research/review，只读验收禁止副作用模式'
        step = dict(item)
        step.pop('permission_mode', None)
        step.pop('verify', None)
        items.append(step)
    if not items:
        return [], ''
    try:
        normalized = worktree_guard._normalize_post_deploy_verify(json.dumps(items, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        return [], f'项目默认验收链无效：{exc}'
    return [dict(item, permission_mode='read_only', verify='none') for item in normalized], ''


def build_dispatch_payload(tasks):
    """Build stable task keys and collision-free node identities for one dispatch."""
    explicit = {t['id'] for t in tasks if 'id' in t}
    keys, used = [], set(explicit)
    for i, task in enumerate(tasks):
        key = task.get('id')
        if key is None:
            key = str(i)
            while key in used:
                key = '_' + key
            used.add(key)
        keys.append(key)
    ids = {key: uuid.uuid4().hex for key in keys}
    nodes = []
    for i, task in enumerate(tasks):
        node_id = ids[keys[i]]
        deps = [ids.get(d, d) for d in task.get('depends_on', [])]
        nodes.append(TaskNode(node_id, deps=deps, task_kind=task['task_kind'],
            role_id=task.get('target_role', ''), scope=task.get('scope_paths', []),
            side_effect_class=task['side_effect_class'],
            idempotency_key=task.get('idempotency_key', ''),
            session_mode=task.get('session_mode') or 'auto').to_dict())
    return nodes, ids, keys


def prune_canceled_projection(out, canceled):
    """Keep only dispatch nodes whose entire upstream chain remains available."""
    while additions := {n['node_id'] for n in out['dag_nodes']
                        if set(n['depends_on']) & canceled} - canceled:
        canceled.update(additions)
    for node in out['dag_nodes']:
        if node['node_id'] in canceled:
            out['delegation_diagnostics'].append({'code': 'canceled_dependency',
                'reason': f"任务 {node['task_id']} 的前置已取消，未启动下游"})
    out['dag_nodes'] = [n for n in out['dag_nodes'] if n['node_id'] not in canceled]
    out['delegations'] = [d for d in out['delegations'] if d[0]['_orch_node_id'] not in canceled]
    out['has_dependencies'] = any(n['depends_on'] for n in out['dag_nodes'])
    return out


def extract_structured_verifications(result):
    """Normalize structured evidence from current and legacy result envelopes."""
    if not isinstance(result, dict):
        return []
    meta = result.get('reply_meta')
    meta = meta if isinstance(meta, dict) else {}
    items = []
    for source, keys in ((meta, ('structured_verifications', 'structured_verification')),
                         (result, ('verifications', 'verification'))):
        for key in keys:
            value = source.get(key)
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, dict) and item not in items:
                    items.append(dict(item))
    return items


def _command_parts(command):
    """Split only unquoted shell sequence separators, never natural language."""
    parts, start, quote, escaped, index = [], 0, '', False, 0
    while index < len(command):
        char = command[index]
        if escaped:
            escaped = False
        elif char == chr(92) and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ''
        elif char in ("'", '"'):
            quote = char
        elif char == ';' or command[index:index + 2] == '&&':
            parts.append(' '.join(command[start:index].split()))
            index += 1 if char == ';' else 2
            start = index
            continue
        index += 1
    parts.append(' '.join(command[start:].split()))
    return parts if not quote and not escaped and all(parts) else []


def match_verified_commands(commands, verifications):
    """Return locked commands covered by successful structured receipts, in order."""
    verified = set()
    for item in verifications:
        if (not isinstance(item, dict) or type(item.get('exit_code')) is not int
                or item['exit_code'] != 0 or item.get('failed_count') not in (None, 0)):
            continue
        command = item.get('command')
        if isinstance(command, str):
            verified.update(_command_parts(command.strip()))
    return [command for command in commands if isinstance(command, str)
            and (parts := _command_parts(command.strip()))
            and all(any(p == actual or equivalent_test_command(p, actual) for actual in verified)
                    for p in parts)]


def _first_int(mapping, *keys, default=0):
    if isinstance(mapping, dict):
        for key in keys:
            val = mapping.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                return int(val)
    return default
def extract_node_telemetry(result, role, started_at, finished_at):
    res = result if isinstance(result, dict) else {}
    meta = res.get('reply_meta') if isinstance(res.get('reply_meta'), dict) else {}
    tm = meta.get('turn_metrics') if isinstance(meta.get('turn_metrics'), dict) else {}
    usage = (tm.get('usage') if isinstance(tm.get('usage'), dict)
             else meta.get('usage') if isinstance(meta.get('usage'), dict)
             else res.get('usage') if isinstance(res.get('usage'), dict) else tm)
    if _first_int(tm, 'segment_count') > 1:
        usage = meta.get('usage') if isinstance(meta.get('usage'), dict) else res.get('usage') if isinstance(res.get('usage'), dict) else usage
    dur = _first_int(tm, 'step_duration_ms', 'duration_ms', default=_first_int(meta, 'duration_ms', default=max(0, int(round((finished_at - started_at) * 1000)))))
    raw_in = _first_int(usage, 'input_tokens', 'prompt_tokens', 'input')
    cached_in = _first_int(usage, 'cached_input_tokens', 'cache_read_input_tokens', 'cached_tokens', 'cache_read_tokens')
    total_in = raw_in + cached_in if 'cache_read_tokens' in usage or raw_in < cached_in else raw_in
    if 'step_input_tokens' in tm or 'step_cache_read_tokens' in tm:
        total_in, cached_in = _first_int(tm, 'step_input_tokens') + _first_int(tm, 'step_cache_read_tokens'), _first_int(tm, 'step_cache_read_tokens')
    return {'started_at': float(started_at), 'finished_at': float(finished_at), 'duration_ms': int(dur),
            'input_tokens': total_in,
            'cached_input_tokens': cached_in,
            'output_tokens': _first_int(tm, 'step_output_tokens', default=_first_int(usage, 'output_tokens', 'completion_tokens', 'output')),
            'model': str(meta.get('effective_model') or meta.get('model') or res.get('model') or role.get('model') or ''),
            'host': str(meta.get('host') or res.get('host') or role.get('host') or ''),
            'attempt': max(1, _first_int(meta, 'attempt', default=_first_int(res, 'attempt', default=1))),
            'rotation_reason': str(meta.get('rotation_reason') or res.get('rotation_reason') or ''),
            'handoff_id': str(meta.get('handoff_id') or res.get('handoff_id') or role.get('_orch_handoff_id') or '')}
