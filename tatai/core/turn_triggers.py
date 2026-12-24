"""Persist automatic turn inputs and project their public transcript events."""
from html import unescape
import json
import re
import sqlite3
from threading import Lock
import time

from tatai.core.prompts import presented_prompt
from tatai.storage import db

TRIGGER_LABELS = {
    'async_watch': '异步守望',
    'schedule': '定时任务',
    'schedule_new': '定时新建会话',
    'post_deploy_continue': '部署后续跑',
    'deploy_handoff_rejected': '发布交接被拒绝',
    'workflow': '工作流触发',
    'gate_rework': '终验返修',
    'async_review_fix': '后台审查修复',
}
TRIGGER_KINDS = frozenset(TRIGGER_LABELS)
WORKTREE_CONTINUATION_KINDS = frozenset({'post_deploy_continue', 'deploy_handoff_rejected'})

_WATCH_RE = re.compile(r'^<tower-async-watch>\s*(.*?)</tower-async-watch>\s*\Z', re.MULTILINE | re.DOTALL)
_SCHEDULE_RE = re.compile(
    r'^<tower-schedule-run\s+([^>]+)>.*?</tower-schedule-run>(?=\s*(?:<tower-async-watch>|\Z))',
    re.MULTILINE | re.DOTALL,
)
_SCHEDULE_ATTR_RE = re.compile(r"""([\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_WATCH_STATES = {
    'ready': '已就绪',
    'state_changed': '状态变更',
    'expired': '已超时',
    'probe_error': '探针异常',
    'relay': '中继唤醒',
}
_DEPLOY_PREFIX = 'Tower 发布终态回执已送达。'
_DEPLOY_REQUEST_PREFIX = 'worktree_post_deploy_'
_DEPLOY_SUMMARY_START = re.compile(r'^Tower\s+发布终态回执\s*(?:[·・•|｜:：]\s*|(?=第\s*\d+\s*批))')
_DEPLOY_BATCH = re.compile(r'^第\s*([0-9]{1,18})\s*批')
_DEPLOY_SEPARATOR = re.compile(r'[·・•|｜:：]')
_DEPLOY_STATUS_RE = re.compile(r'^<tower-worktree-status>\s*(.*?)</tower-worktree-status>', re.MULTILINE | re.DOTALL)
_write_lock = Lock()
_write_rev = 0


def _text(value):
    return value if isinstance(value, str) else ''


def _detail_text(value):
    if isinstance(value, str):
        return value.strip()
    if type(value) in (int, float):
        return str(value)
    if isinstance(value, (list, tuple)):
        return '\n'.join(filter(None, (_detail_text(item) for item in value)))
    return ''


def _compact(value, limit=120):
    line = ' '.join(_text(value).split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + '…'


def _details(*items):
    return [{'label': label, 'value': value} for label, value in items]


def build_trigger_payload(kind, *, summary, label=None, prompt='', user_note='', details=None,
                          raw_context=None, show_preview=False, **extra):
    """Build the shared JSON payload for a system-trigger timeline event."""
    if not isinstance(kind, str) or kind not in TRIGGER_KINDS:
        raise ValueError(f'Unknown turn trigger kind: {kind!r}')
    label = _text(label).strip() or TRIGGER_LABELS[kind]
    public_details = []
    for item in details if isinstance(details, (list, tuple)) else ():
        if isinstance(item, dict):
            name = _text(item.get('label')).strip()
            value = _detail_text(item.get('value'))
            if name and value:
                public_details.append({'label': name, 'value': value})
    return {
        **extra,
        'kind': kind,
        'label': label,
        'summary': _compact(summary) or label,
        'show_preview': show_preview is True,
        'user_note': _text(user_note).strip(),
        'prompt': _text(prompt),
        'details': public_details,
        'raw_context': raw_context if isinstance(raw_context, (dict, list, str)) else None,
    }


def build_async_watch_trigger(job, run, *, prompt, context, remaining_wakeups=None):
    meta = job.get('watch_meta') or {}
    snapshot = context if isinstance(context, dict) else {}
    external_ids = snapshot.get('external_ids', meta.get('external_ids'))
    artifacts = snapshot.get('artifact_paths', meta.get('artifact_paths'))
    target = '、'.join(_detail_text(external_ids).splitlines()) or _text(job.get('name')).strip()
    watch_trigger = snapshot.get('watch_trigger') or run.get('watch_trigger')
    verdict = snapshot.get('observe_verdict', meta.get('observe_last_verdict'))
    state = _WATCH_STATES.get(_text(watch_trigger), '已唤醒')
    if watch_trigger == 'ready' and verdict:
        state = '状态变更'
    if remaining_wakeups is None:
        remaining_wakeups = snapshot.get('remaining_wakeups')
    remaining = f'剩余唤醒 {remaining_wakeups} 次' if type(remaining_wakeups) is int else ''
    controller = _text(meta.get('team_controller_role_id')).strip()
    controller_state = {
        'team_controller_role_id': controller,
        'team_escalated_to_coordinator': meta.get('team_escalated_to_coordinator') is True,
    } if controller else {}
    return build_trigger_payload(
        'async_watch', summary=' · '.join(filter(None, (_compact(target, 72), state, remaining))),
        prompt=_watch_parts(_schedule_parts(_text(prompt))[0])[0], raw_context=context,
        details=_details(
            ('外部作业', external_ids), ('触发原因', state), ('关联产物', artifacts),
            ('剩余唤醒', remaining_wakeups), ('退出码', snapshot.get('exit_code', run.get('exit_code'))),
            ('裁判结论', verdict), ('裁判说明', snapshot.get('observe_reason', meta.get('observe_last_reason'))),
            ('探针错误', snapshot.get('error', run.get('error'))),
        ),
        job_id=job.get('job_id'), run_id=run.get('run_id'),
        watch_trigger=watch_trigger, remaining_wakeups=remaining_wakeups, **controller_state,
    )


def build_schedule_trigger(job, run, *, prompt, is_new_session=False):
    kind = 'schedule_new' if is_new_session else 'schedule'
    name = _compact(job.get('name'), 48) or TRIGGER_LABELS[kind]
    summary = name
    if is_new_session:
        goal = next((line for line in _text(prompt).splitlines() if line.strip()), '')
        if goal:
            summary += ' · ' + _compact(goal, 64)
    return build_trigger_payload(
        kind, summary=summary, prompt=prompt, show_preview=is_new_session,
        details=_details(
            ('任务名称', job.get('name')), ('Cron 表达式', job.get('cron_expr')),
            ('间隔（秒）', job.get('interval_seconds')),
        ),
        job_id=job.get('job_id'), run_id=run.get('run_id'), schedule_kind=job.get('schedule_kind'),
    )


def build_post_deploy_continue_trigger(pending, *, prompt=''):
    seq = pending.get('batch_seq')
    state = pending.get('batch_state')
    outcome = pending.get('outcome')
    commit = pending.get('post_deploy_commit')
    receipt = pending.get('receipt')
    batch = f'第 {seq} 批' if _detail_text(seq) else ''
    summary = ' · '.join(filter(None, ('Tower 发布终态回执', batch, _text(state).strip())))
    return build_trigger_payload(
        'post_deploy_continue', summary=summary, prompt=prompt, raw_context=receipt,
        details=_details(('批次', batch), ('批次状态', state), ('结算结果', outcome),
                         ('部署后提交', commit), ('部署回执', receipt)),
        batch_seq=seq, batch_state=state, outcome=outcome, post_deploy_commit=commit, receipt=receipt,
    )


def build_deploy_handoff_rejected_trigger(pending, *, prompt=''):
    reason = _text(pending.get('reason')).strip()
    message = _text(pending.get('message')).strip()
    return build_trigger_payload(
        'deploy_handoff_rejected', summary='Tower 发布交接被拒绝', prompt=prompt,
        details=_details(('原因', message)), reason=reason,
    )


def build_workflow_trigger(*, display_text, prompt='', source='', node_key='', stage_mode=''):
    return build_trigger_payload(
        'workflow', summary=display_text, prompt=prompt,
        details=_details(('来源', source), ('流程节点', node_key), ('执行模式', stage_mode)),
        source=_text(source), node_key=_text(node_key), stage_mode=_text(stage_mode),
    )


def build_gate_rework_trigger(gate_state, *, prompt, note=''):
    round_number = gate_state.get('round')
    issues = gate_state.get('hard_issues')
    issue_count = len(issues) if isinstance(issues, (list, tuple)) else None
    return build_trigger_payload(
        'gate_rework', summary=' · '.join(filter(None, (
            '终验返修', f'第 {round_number} 轮' if _detail_text(round_number) else '',
            f'{issue_count} 项问题' if issue_count is not None else '',
        ))), prompt=prompt, user_note=note,
        details=_details(('门禁结论', gate_state.get('summary'))),
        raw_context=gate_state, gate_round=round_number, issue_count=issue_count,
    )


def build_async_review_fix_trigger(alert_meta, *, prompt):
    findings = alert_meta.get('findings')
    issue_count = len(findings) if isinstance(findings, (list, tuple)) else None
    summary = alert_meta.get('summary') or (f'{issue_count} 项问题' if issue_count is not None else '')
    return build_trigger_payload(
        'async_review_fix', summary=summary, prompt=prompt, raw_context=alert_meta,
        alert_id=alert_meta.get('alert_id'), issue_count=issue_count,
    )


def _note_write():
    global _write_rev
    with _write_lock:
        _write_rev += 1


def record_turn_trigger(session_id, request_id, trigger_payload, *, created_at=None, data_dir=None):
    """Store the trigger before dispatch. An empty session ID awaits launch binding."""
    if not isinstance(session_id, str) or not isinstance(request_id, str) or not request_id.strip():
        raise ValueError('A turn trigger requires a session ID string and a non-empty request ID')
    kind = trigger_payload.get('kind')
    if not isinstance(kind, str) or kind not in TRIGGER_KINDS:
        raise ValueError(f'Unknown turn trigger kind: {kind!r}')
    payload_json = json.dumps(trigger_payload, ensure_ascii=False, allow_nan=False)
    created_at = time.time() if created_at is None else created_at
    with db.open_db(data_dir) as conn, db.write_transaction(conn):
        changed = conn.execute(
            '''INSERT INTO turn_triggers(session_id, request_id, kind, payload_json, created_at)
               SELECT ?, ?, ?, ?, ?
                WHERE ? <> '' OR NOT EXISTS (
                    SELECT 1 FROM turn_triggers WHERE request_id = ? AND session_id <> ''
                )
               ON CONFLICT(session_id, request_id) DO UPDATE SET
                    kind = excluded.kind, payload_json = excluded.payload_json
                WHERE turn_triggers.payload_json <> excluded.payload_json''',
            (session_id, request_id, kind, payload_json, created_at, session_id, request_id),
        ).rowcount
    if changed:
        _note_write()


def bind_turn_trigger_session(request_id, session_id, *, data_dir=None):
    """Move a pending trigger to its launched session, keeping any existing scoped record."""
    if not request_id or not session_id:
        return False
    try:
        with db.open_db(data_dir, readonly=True) as conn:
            pending = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'turn_triggers'",
            ).fetchone()
            if not pending or not conn.execute(
                "SELECT 1 FROM turn_triggers WHERE session_id = '' AND request_id = ?", (request_id,),
            ).fetchone():
                return False
    except FileNotFoundError:
        return False
    with db.open_db(data_dir) as conn, db.write_transaction(conn):
        conn.execute(
            """INSERT INTO turn_triggers(session_id, request_id, kind, payload_json, created_at)
               SELECT ?, request_id, kind, payload_json, created_at
                 FROM turn_triggers WHERE session_id = '' AND request_id = ?
               ON CONFLICT(session_id, request_id) DO NOTHING""",
            (session_id, request_id),
        )
        changed = conn.execute(
            "DELETE FROM turn_triggers WHERE session_id = '' AND request_id = ?", (request_id,),
        ).rowcount
    if changed:
        _note_write()
    return bool(changed)


def trigger_write_rev():
    return _write_rev


def _request_ids(request_ids):
    return list(dict.fromkeys(rid for rid in request_ids if isinstance(rid, str) and rid))


def load_session_triggers(session_id, request_ids=None, *, data_dir=None):
    """Load scoped triggers, falling back to pending launches for explicit IDs."""
    ids = _request_ids(request_ids) if request_ids is not None else None
    if ids == []:
        return {}
    try:
        with db.open_db(data_dir, readonly=True) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'turn_triggers'",
            ).fetchone():
                return {}
            if ids is None:
                rows = conn.execute(
                    'SELECT request_id, payload_json FROM turn_triggers WHERE session_id = ?', (session_id,),
                ).fetchall()
            else:
                rows = []
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    placeholders = ','.join('?' for _ in chunk)
                    rows.extend(conn.execute(
                        f"""SELECT request_id, payload_json FROM turn_triggers
                             WHERE session_id IN ('', ?) AND request_id IN ({placeholders})
                             ORDER BY session_id""",
                        (session_id, *chunk),
                    ))
    except OSError:
        return {}
    except sqlite3.OperationalError as exc:
        if any(reason in str(exc).lower() for reason in (
            'disk i/o error', 'readonly database', 'unable to open database',
            'database or disk is full', 'no such table',
        )):
            return {}
        raise
    return {row['request_id']: json.loads(row['payload_json']) for row in rows}


def is_system_trigger_message(message):
    return isinstance(message, dict) and message.get('kind') == 'system_trigger'


def is_human_user_message(message):
    if not isinstance(message, dict) or message.get('role') != 'user':
        return False
    kinds = ('worktree_conflict_child', 'worktree_deploy_child', 'user_confirmation', 'system_trigger')
    meta = _team_meta(message)
    return all(
        source.get('kind') not in kinds and not any(source.get(kind) for kind in kinds)
        for source in (message, meta)
    )


def is_turn_boundary_message(message):
    return isinstance(message, dict) and (message.get('role') == 'user' or is_system_trigger_message(message))


def make_system_trigger_message(trigger, *, timestamp=None, request_id=None, text=None):
    return {
        'role': 'event', 'kind': 'system_trigger', 'phase': 'event',
        'timestamp': timestamp, 'request_id': request_id,
        'text': _compact(text) or trigger['summary'], 'trigger': trigger,
    }


def _team_meta(message):
    meta = message.get('team_meta')
    return meta if isinstance(meta, dict) else {}


def _watch_parts(text):
    """Decode the historical JSON suffix, keeping its instructions and any undecodable text."""
    match = _WATCH_RE.search(text)
    if match is None:
        return text, None
    body = match[1]
    for line_start in re.finditer(r'^\s*\{', body, re.MULTILINE):
        try:
            value = json.loads(body[line_start.start():])
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            body, context = body[:line_start.start()].strip(), value
            break
    else:
        context = body
        body = ''
    base = text[:match.start()].strip()
    return '\n\n'.join(filter(None, (base, body))), context


def _schedule_parts(text):
    match = _SCHEDULE_RE.search(text)
    if match is None:
        return text, {}
    attrs = {key: unescape(double or single) for key, double, single in _SCHEDULE_ATTR_RE.findall(match[1])}
    if not attrs.get('job_id') or not attrs.get('run_id'):
        return text, {}
    return (text[:match.start()] + text[match.end():]).strip(), attrs


def _project_schedule_run(message, row):
    prompt = _text(presented_prompt(message.get('text'))[0])
    prompt, _ = _schedule_parts(prompt)
    config = row['target_config']
    if row['target_kind'] in ('script_check', 'session_watch'):
        config = (config.get('escalate_target') or {}).get('target_config') or {}
    if row['job_kind'] == 'async_watch':
        prompt, snapshot = _watch_parts(prompt)
        meta = row.get('watch_meta') or {}
        context = {
            key: meta[key] for key in ('external_ids', 'artifact_paths', 'next_action', 'last_check_excerpt')
            if key in meta
        }
        context.update({key: row[key] for key in (
            'watch_trigger', 'root_run_id', 'expires_at', 'stdout_tail', 'stderr_tail', 'exit_code', 'summary', 'error',
        ) if row.get(key) is not None})
        if isinstance(snapshot, dict):
            context.update(snapshot)
        elif snapshot:
            context['legacy_watch_context'] = snapshot
        return build_async_watch_trigger(row, row, prompt=prompt.strip() or config.get('prompt', ''), context=context)
    return build_schedule_trigger(
        row, row, prompt=prompt.strip() or config.get('prompt', ''), is_new_session=row['target_kind'] == 'new_session',
    )


def _project_legacy_trigger(message):
    """Only recognize reserved historical envelopes and explicit team metadata."""
    meta = _team_meta(message)
    raw_text = _text(message.get('text'))
    text = _text(presented_prompt(raw_text)[0]).strip()
    status = _DEPLOY_STATUS_RE.search(raw_text)
    summary = _DEPLOY_SUMMARY_START.match(text.split('\n', 1)[0])
    has_deploy_request = _text(message.get('request_id')).startswith(_DEPLOY_REQUEST_PREFIX)
    full_receipt = (text.startswith(_DEPLOY_PREFIX)
                    or (status and raw_text[status.end():].lstrip().startswith(_DEPLOY_PREFIX)))
    if summary or has_deploy_request or full_receipt or meta.get('internal_worktree_task') == 'post_deploy_continue':
        pending = dict(meta)
        if summary:
            suffix = summary.string[summary.end():].strip()
            batch = _DEPLOY_BATCH.match(suffix)
            if batch:
                if pending.get('batch_seq') is None:
                    pending['batch_seq'] = int(batch[1])
                suffix = suffix[batch.end():]
            parts = [part.strip() for part in _DEPLOY_SEPARATOR.split(suffix) if part.strip()]
            if parts and not pending.get('batch_state'):
                pending['batch_state'] = parts[-1]
        if not pending.get('receipt') and status:
            pending['receipt'] = status[1].splitlines()
        return build_post_deploy_continue_trigger(pending, prompt=text if full_receipt else raw_text)
    prompt, attrs = _schedule_parts(text)
    prompt, context = _watch_parts(prompt)
    if context is not None:
        return build_async_watch_trigger(attrs, attrs, prompt=prompt, context=context)
    if attrs:
        return build_schedule_trigger(attrs, attrs, prompt=prompt, is_new_session=attrs.get('target_kind') == 'new_session')
    if meta.get('gate_rework'):
        state = meta['gate_rework'] if isinstance(meta['gate_rework'], dict) else {'round': meta.get('from_gate_round')}
        return build_gate_rework_trigger(state, prompt=text, note=meta.get('user_note', ''))
    if meta.get('async_review_fix'):
        alert = meta['async_review_fix'] if isinstance(meta['async_review_fix'], dict) else meta
        return build_async_review_fix_trigger(alert, prompt=text)
    if message.get('workflow_trigger') is True or meta.get('source') == 'larkai_workflow':
        return build_workflow_trigger(display_text=text, prompt=text, source=meta.get('source') or 'larkai_workflow',
                                      node_key=meta.get('node_key'), stage_mode=meta.get('stage_mode'))
    return None


def is_legacy_system_trigger_text(text):
    """Recognize reserved automatic-turn markers in older host or ledger text."""
    text = _text(text).lstrip()
    if ('<tower-async-watch>' in text or '<tower-schedule-run' in text
            or text.startswith(_DEPLOY_PREFIX) or _DEPLOY_SUMMARY_START.match(text)):
        return True
    status = _DEPLOY_STATUS_RE.match(text)
    return bool(status and text[status.end():].lstrip().startswith(_DEPLOY_PREFIX))


def _potential_legacy_trigger(message):
    text = _text(message.get('text'))
    meta = _team_meta(message)
    return bool(
        is_legacy_system_trigger_text(text) or _DEPLOY_PREFIX in text
        or _text(message.get('request_id')).startswith(_DEPLOY_REQUEST_PREFIX)
        or message.get('workflow_trigger') is True
        or meta.get('internal_worktree_task') == 'post_deploy_continue'
        or meta.get('gate_rework') or meta.get('async_review_fix') or meta.get('source') == 'larkai_workflow'
    )


def has_potential_system_trigger(messages):
    return any(is_human_user_message(msg) and (msg.get('request_id') or _potential_legacy_trigger(msg))
               for msg in messages)


def project_system_trigger_messages(board, session_id, messages, *, data_dir=None):
    """Project automatic user inputs without mutating the host's transcript."""
    if not has_potential_system_trigger(messages):
        return messages
    data_dir = data_dir if data_dir is not None else getattr(board, 'data_dir', None)
    request_ids = _request_ids(msg.get('request_id') for msg in messages if is_human_user_message(msg))
    recorded = load_session_triggers(session_id, request_ids, data_dir=data_dir)
    missing = set(request_ids).difference(recorded)
    historical = {}
    if missing:
        from tatai.core.schedule_store import list_runs_with_jobs_for_session

        for run in list_runs_with_jobs_for_session(session_id, missing, data_dir=data_dir):
            request_id = run['request_id']
            if request_id in missing:
                chosen = historical.setdefault(request_id, run)
                if chosen['target_session_id'] != session_id and run['target_session_id'] == session_id:
                    historical[request_id] = run
    result = []
    for message in messages:
        if is_human_user_message(message):
            request_id = _text(message.get('request_id'))
            trigger = recorded.get(request_id)
            if trigger is None and request_id in historical:
                trigger = _project_schedule_run(message, historical[request_id])
            if trigger is None and _potential_legacy_trigger(message):
                trigger = _project_legacy_trigger(message)
            if trigger is not None:
                message = make_system_trigger_message(
                    trigger, timestamp=message.get('timestamp'), request_id=message.get('request_id'),
                )
        result.append(message)
    return result
