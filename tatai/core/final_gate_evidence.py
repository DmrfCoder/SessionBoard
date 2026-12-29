"""Extract structured execution facts for the closing review."""
import os
import re
from collections.abc import Mapping

from tatai.core import team_policy, teams


RECEIPT_EXECUTION_META_KEYS = ('host', 'model', 'effort', 'effective_level', 'action_mode', 'harness')
_FAILURE_STATES = {'failed', 'blocked', 'fail', 'error', 'reject', 'revise', 'request_changes'}
_VERDICT_TAG = re.compile(
    r"""<tower-verdict\b[^>]*\bstatus\s*=\s*["']?(PASS|FAIL|REVISE|REJECT|REQUEST_CHANGES)\b""", re.I,
)
_MACHINE_ERROR = re.compile(
    r'^\s*(?-i:Traceback \(most recent call last\)|FAILED\b|(?:FAIL|ERROR):)'
    r'|(?:\bexit\s+code|\breturncode|退出码)\s*[:=：]?\s*[`*]*\s*-?[1-9]\d*\b',
    re.M | re.I,
)
_QUEUED_INSTALL = re.compile(
    r'--wait-idle\b|(?:覆盖安装|本机安装|本地安装)[^。；;\n]{0,32}(?:排队|等待[^。；;\n]{0,12}收尾)'
    r'|(?:排队|等待)[^。；;\n]{0,24}(?:覆盖安装|本机安装|本地安装)(?:[^。；;\n]{0,12}收尾)?',
)
_FULL_SCOPE = {'.', '/', '*', '**'}
_VERIFICATION_ACTIONS = {'ops', 'verify', 'test', 'qa'}
_READ_ONLY_ACTIONS = {'review', 'research', 'plan'}


def _objective_steps(receipts, roles, *, cwd=None):
    for index, receipt in enumerate(receipts or (), 1):
        if not isinstance(receipt, Mapping):
            continue
        meta = receipt.get('meta') or {}
        if (receipt.get('entry_kind') not in {None, 'role_reply'}
                or meta.get('is_coordinator') or receipt.get('is_coordinator') or meta.get('delegated_to')):
            continue
        role = receipt.get('role_id') or receipt.get('role') or ''
        config = (roles or {}).get(role, {})
        fields = {**receipt, **meta}
        action = str(fields.get('action_mode') or config.get('action_mode') or '').strip().lower()
        permission = fields.get('permission_mode') or config.get('permission_mode')
        review = action == 'review' or (
            not action and (fields.get('review_gate') or config.get('review_gate') or role == 'reviewer')
        )
        tag_status, body = teams.extract_and_strip_step_status(str(receipt.get('reply') or receipt.get('text') or ''))
        status = str(fields.get('step_status') or '').strip().lower()
        if status not in teams.VALID_STEP_STATUSES:
            status = tag_status or ''
        verdict = str(fields.get('verdict') or '').strip().lower()
        if not verdict:
            tag = _VERDICT_TAG.search(body)
            verdict = tag[1].lower() if tag else ''
        worker_error = fields.get('worker_error')
        machine_error = _MACHINE_ERROR.search(body) if status not in {'ok', 'waiting'} else None
        failure = worker_error or (status if status in _FAILURE_STATES else '') or (
            verdict if verdict in _FAILURE_STATES else ''
        ) or (machine_error.group().strip() if machine_error else '')
        commits = [delta for delta in fields.get('commit_deltas') or () if isinstance(delta, Mapping)]
        files = teams.normalize_delegate_scope([
            *(fields.get('changed_files') or fields.get('scoped_changed_files') or ()),
            *(fields.get('external_changed_files') or ()),
            *(os.path.join(delta['worktree'], path) if cwd is not None and delta.get('worktree') else path
              for delta in commits for path in delta.get('files') or ()),
        ])
        scopes = teams.normalize_delegate_scope(fields.get('scope_paths'))
        if cwd is not None:
            files = teams.canonicalize_workspace_paths(files, cwd=cwd)
            scopes = teams.canonicalize_workspace_paths(
                scopes, cwd=cwd, keep_full_scope=True,
            )
        changed_files = [path.removesuffix(' (已删除/还原)') for path in files]
        if cwd is not None:
            changed_files = list(dict.fromkeys(changed_files))
        yield {
            'seq': receipt['seq'] if type(receipt.get('seq')) is int else index,
            'role': role, 'action_mode': 'review' if review else action,
            'independent_review': review and permission not in {'write', 'standard'},
            'slice_label': fields.get('slice_label') or '',
            'scope_paths': scopes,
            'changed_files': changed_files,
            'committed': bool(commits or fields.get('committed')),
            'tree_sha': fields.get('tree_sha') or fields.get('verified_tree_sha') or fields.get('code_version') or '',
            'step_status': status, 'verdict': verdict.upper(), 'reply': body,
            'failure': str(failure or ''),
            **{key: fields[key] for key in (*RECEIPT_EXECUTION_META_KEYS, 'phase') if key != 'action_mode' and fields.get(key)},
        }


def _overlap(left, right):
    if not left or not right:
        return False
    if _FULL_SCOPE.intersection(left) or _FULL_SCOPE.intersection(right):
        return True
    return teams.is_narrow_scope(left) and teams.is_narrow_scope(right) and teams.scopes_overlap(left, right)


def _same_slice(left, right):
    return bool(left['slice_label'] and left['slice_label'] == right['slice_label'])


def _same_scope(left, right):
    return _same_slice(left, right) or _overlap(left['scope_paths'], right['scope_paths'])


def _unscoped(step):
    return not (step['slice_label'] or step['scope_paths'])


def _code_writes(steps):
    return [
        s for s in steps if s['committed']
        or (s['changed_files'] and not team_policy.is_pure_doc_changes(s['changed_files']))
    ]


def _same_tree(left, right, writes):
    return not (left['tree_sha'] and right['tree_sha'] and left['tree_sha'] != right['tree_sha']) and not any(
        left['seq'] < write['seq'] <= right['seq'] for write in writes
    )


def unresolved_waiting_steps(steps):
    writes = _code_writes(steps)

    def scoped(step):
        return step['slice_label'] or teams.is_narrow_scope(step['scope_paths'])

    return [
        s['seq'] for s in steps if s['step_status'] == 'waiting' and not any(
            later['seq'] > s['seq'] and not later['failure'] and later['step_status'] == 'ok'
            and later['action_mode'] not in _READ_ONLY_ACTIONS
            and (_same_scope(s, later) if scoped(s) else (
                not scoped(later) and s['role'] and s['role'] == later['role'] and _same_tree(s, later, writes)
            ))
            for later in steps
        )
    ]


def _verification(step):
    return (
        not step['failure'] and step['step_status'] != 'waiting'
        and step['action_mode'] not in _READ_ONLY_ACTIONS | {'code'}
        and (not (step['changed_files'] or step['committed']) or step['action_mode'] in _VERIFICATION_ACTIONS)
        and (step['step_status'] == 'ok' or (step['action_mode'] in _VERIFICATION_ACTIONS and bool(step['reply'].strip())))
    )


def _resolves_failure(failed, later, writes):
    if later['failure'] or later['step_status'] == 'waiting':
        return False
    if failed['action_mode'] == 'review':
        return (
            later['independent_review'] and later['verdict'] == 'PASS'
            and (_unscoped(failed) or _same_scope(failed, later) or _FULL_SCOPE.intersection(later['scope_paths']))
        )
    intervening = [step for step in writes if failed['seq'] < step['seq'] <= later['seq']]
    if (_same_tree(failed, later, intervening) and failed['role'] and failed['role'] == later['role']
            and later['step_status'] == 'ok' and later['action_mode'] not in _READ_ONLY_ACTIONS
            and not team_policy.is_pure_doc_changes(later['changed_files'])
            and (_FULL_SCOPE.intersection(later['scope_paths']) or (
                _unscoped(later) if _unscoped(failed) else _same_scope(failed, later)
            ))):
        return True
    failed_paths = failed['scope_paths'] or failed['changed_files']
    general_retry = not failed_paths and (
        _same_slice(failed, later) if failed['slice_label']
        else (bool(failed['role'] and failed['role'] == later['role']) or _unscoped(later))
    )
    return _verification(later) and any(
        write['seq'] < later['seq']
        and (not (write['tree_sha'] and later['tree_sha']) or write['tree_sha'] == later['tree_sha'])
        and (general_retry or any(
            _overlap(failed_paths, [path])
            and (_same_slice(failed, later) or _overlap(later['scope_paths'], [path]))
            for path in write['changed_files']
        ))
        for write in intervening
    )


def _current_steps(steps, writes, latest_write_seq):
    boundary = max(latest_write_seq, writes[-1]['seq'] if writes else 0)
    current = [step for step in steps if step['seq'] >= boundary]
    written_tree = writes[-1]['tree_sha'] if writes and writes[-1]['seq'] == boundary else ''
    tree = written_tree or next((step['tree_sha'] for step in reversed(current) if step['tree_sha']), '')
    return [step for step in current if not step['tree_sha'] or step['tree_sha'] == tree]


def summarize_objective_steps(receipts, *, latest_write_seq=0, roles=None, cwd=None) -> tuple[list[dict], list[int]]:
    """Return ordered execution facts and failures without a matching applicable recovery."""
    steps = sorted(_objective_steps(receipts, roles, cwd=cwd), key=lambda step: step['seq'])
    writes = _code_writes(steps)
    current = _current_steps(steps, writes, latest_write_seq)
    unresolved = [
        failed['seq'] for failed in steps if failed['failure'] and not any(
            later['seq'] > failed['seq']
            and _resolves_failure(failed, later, writes)
            for later in current
        )
    ]
    return steps, unresolved


def extract_receipt_signals(receipts, *, latest_write_seq=0, roles=None, cwd=None) -> dict:
    steps, unresolved = summarize_objective_steps(receipts, latest_write_seq=latest_write_seq, roles=roles, cwd=cwd)
    writes = _code_writes(steps)
    boundary = max(latest_write_seq, writes[-1]['seq'] if writes else 0)
    current = _current_steps(steps, writes, latest_write_seq)
    return {
        'has_failure_signal': bool(unresolved), 'unresolved_failure_seqs': unresolved,
        'unresolved_waiting_seqs': unresolved_waiting_steps(steps),
        'current_tree_failure_seqs': [seq for seq in unresolved if seq >= boundary],
        'has_current_ok_step': any(
            not s['failure'] and s['step_status'] == 'ok' and s['action_mode'] not in _READ_ONLY_ACTIONS
            for s in current
        ),
        'has_passing_verification': any(_verification(step) for step in current),
        'has_independent_review_pass': any(
            step['independent_review'] and step['verdict'] == 'PASS' and not step['failure']
            and step['step_status'] != 'waiting'
            for step in current
        ),
        'queued_local_install_signal': any(_QUEUED_INSTALL.search(step['reply']) for step in steps),
        'has_skip_or_warning_signal': False, 'heavy_ops_evidenced': [], 'uncontrollable_env_signal': False,
        'negative_excerpts': [
            {'seq': step['seq'], 'role': step['role'], 'kind': 'failure', 'text': step['failure']}
            for step in steps if step['failure']
        ],
    }


def detect_heavy_ops(text):
    return []


def is_actionable_waiver_reason(reason):
    return False
