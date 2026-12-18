"""A session's transcript as the browser sees it, whichever host it belongs to.

Dispatches to the host readers in tatai.hosts.*.transcript; until the host
adapter interface exists (M1-4) this module imports them directly.
"""
from ast import literal_eval
import base64
import binascii
import hashlib
import json
from pathlib import Path
from queue import Full, Queue
import re
import threading

import antigravity_sessions
import claude_sessions
import followup_outbox
from inline_images import read_saved_image
import session_hosts

from tatai.core import turn_triggers
from tatai.core.events import content_stamp, raw_transcript_cache_stamp
from tatai.core.prompts import editable_prompt
from tatai.core.transcript_cache import (
    _session_transcript_lock, _transcript_lock, get_transcript_snapshot, put_transcript_snapshot,
)
from tatai.core.turn_metrics import parse_timestamp_seconds
from tatai.core.worktree_guard import CANCEL_DEPLOY_CALLBACK_TAG, POST_DEPLOY_REPORT_TAG, strip_worktree_deploy_callback_cancel
from tatai.hosts.antigravity.transcript import read_antigravity_transcript
from tatai.hosts.claude.transcript import read_claude_transcript
from tatai.hosts.codex.transcript import _read_codex_transcript

WORKTREE_CONFLICT_PROMPT = '【Tower 内部任务】解冲突并复测'
_POST_DEPLOY_REPORT_TRIGGER = re.compile(rf'(?m)^<{POST_DEPLOY_REPORT_TAG}(?=[\s>])')


def _is_post_deploy_report_trigger(message):
    return message.get('role') == 'user' and bool(_POST_DEPLOY_REPORT_TRIGGER.search(message.get('text') or ''))


def _has_deploy_callback_tag(message):
    text = message.get('text')
    return message.get('role') == 'assistant' and isinstance(text, str) and CANCEL_DEPLOY_CALLBACK_TAG in text.lower()


def _has_hallucinated_turn_tail(message):
    text = message.get('text')
    if message.get('role') != 'assistant' or not isinstance(text, str) or '<' not in text:
        return False
    lowered = text.lower()
    if not any(marker in lowered for marker in (
            '<system_message>', '<session-board-request>', '<tower-team-context>', '<tower-worktree-context>')):
        return False
    from tatai.core import teams
    return teams.truncate_hallucinated_turn_tail(text)[1]


def is_worktree_conflict_request(meta):
    return (meta.get('internal_worktree_task') == 'resolve_conflict'
            or str(meta.get('request_id') or '').startswith('worktree_conflict_'))


def is_worktree_conflict_trigger(message):
    if message.get('role') != 'user':
        return False
    if is_worktree_conflict_request(message) or is_worktree_conflict_request(message.get('team_meta') or {}):
        return True
    text = message.get('text') or ''
    return WORKTREE_CONFLICT_PROMPT in text and editable_prompt(text).lstrip().startswith(WORKTREE_CONFLICT_PROMPT)


def _conflict_prompt_details(text):
    prompt = editable_prompt(text or '').lstrip()
    if not prompt.startswith(WORKTREE_CONFLICT_PROMPT):
        return {}
    attempt = re.search(r'第\s*(\d+)\s*次', prompt.splitlines()[0])
    branch = re.search(r'^目标主干分支[：:][ \t]*([^\n]+)', prompt, re.MULTILINE)
    files = []
    if section := re.search(r'^冲突文件[：:][ \t]*\n((?:[ \t]*- [^\n]+(?:\n|$))+)', prompt, re.MULTILINE):
        for line in section[1].splitlines():
            path = line.strip()[2:].strip()
            if path.startswith(("'", '"')):
                try:
                    path = literal_eval(path)
                except (ValueError, SyntaxError):
                    pass
            if isinstance(path, str) and path:
                files.append(path)
    return {'attempt': int(attempt[1]) if attempt else None,
            'target_branch': branch[1].strip() if branch else None, 'conflict_files': files or None}


def _conflict_job_attempts(board, session_id):
    from tatai.web.handlers import worktree

    store = worktree.worktree_store(board)
    by_id, _ = worktree._bound_records(store)
    record = by_id.get(session_id) or {}
    if not record.get('managed_by_tower') or worktree._record_sid(record) != session_id:
        return []
    attempts = []
    for job in store.list_integration_jobs(worktree_session_id=record['session_id']):
        meta = job['meta']
        state = 'running' if job['state'] == 'conflict_returning' else (
            'blocked' if job['state'] == 'blocked' else 'completed'
        )
        requests = meta.get('conflict_requests') or {}
        for request_id, details in requests.items():
            attempts.append(dict(details, request_id=request_id, job_id=job['job_id'], updated_at=job['updated_at']))
        if not requests and job['conflict_attempts']:
            attempts.append({
                'request_id': meta.get('request_id'), 'job_id': job['job_id'], 'state': state,
                'attempt': job['conflict_attempts'], 'target_branch': job['target_branch'],
                'conflict_files': meta.get('conflict_files'), 'started_at': job['created_at'],
                'updated_at': job['updated_at'],
            })
    return attempts


def _match_conflict_attempt(attempts, message, details, *, latest):
    request_id = details.get('request_id')
    if request_id:
        return next((item for item in attempts if item['request_id'] == request_id), {})
    job_id = details.get('job_id')
    candidates = [item for item in attempts if all(
        details.get(key) is None or details[key] == item.get(key)
        for key in ('job_id', 'attempt', 'target_branch')
    )]
    stamp = parse_timestamp_seconds(message.get('timestamp'))
    if stamp is not None:
        candidates = [item for item in candidates if item['started_at'] - 1 <= stamp and (
            stamp <= item['updated_at'] + 1 or latest and item['state'] == 'running'
        )]
        return max(candidates, key=lambda item: item['started_at'], default={})
    if len(candidates) == 1 and (job_id or latest):
        return candidates[0]
    return {}


def annotate_worktree_conflict_messages(board, session_id, messages):
    """Project conflict episode metadata over native and team transcript messages."""
    groups = []
    start = None
    for index, message in enumerate(messages):
        trigger = is_worktree_conflict_trigger(message)
        if (trigger or turn_triggers.is_human_user_message(message)
                or turn_triggers.is_system_trigger_message(message)):
            if start is not None:
                groups.append((start, index))
            start = index if trigger else None
    if start is not None:
        groups.append((start, len(messages)))
    if not groups:
        return messages

    attempts = _conflict_job_attempts(board, session_id)
    annotated = list(messages)
    for start, end in groups:
        trigger = messages[start]
        details = _conflict_prompt_details(trigger.get('text'))
        for meta in (trigger.get('team_meta') or {}, trigger):
            for key in ('request_id', 'job_id', 'attempt', 'target_branch', 'conflict_files', 'manual'):
                if meta.get(key) is not None:
                    details[key] = meta[key]
        request_id = details.get('request_id') or f'idx:{start}'
        job = _match_conflict_attempt(attempts, trigger, details, latest=end == len(messages))
        attempt = details.get('attempt') or job.get('attempt')
        files = details.get('conflict_files')
        if files is None:
            files = job.get('conflict_files') or []
        fields = {
            'worktree_conflict_child': True,
            'worktree_conflict_group': f'conflict:{request_id}',
            'worktree_conflict_attempt': int(attempt) if str(attempt).isdigit() else None,
            'worktree_conflict_branch': details.get('target_branch') or job.get('target_branch'),
            'worktree_conflict_files': [path for path in files if isinstance(path, str)] if isinstance(files, list) else [],
            'worktree_conflict_state': job.get('state') or 'completed',
            'worktree_conflict_manual': bool(details.get('manual', job.get('manual'))),
        }
        for index in range(start, end):
            annotated[index] = dict(messages[index], **fields, worktree_conflict_trigger=index == start)
    return annotated


def _with_worktree_conflict_messages(board, session_id, result):
    messages = result.get('messages') or []
    annotated = annotate_worktree_conflict_messages(board, session_id, messages)
    if annotated is messages:
        return result
    groups = [{
        key: value for key, value in message.items() if key.startswith('worktree_conflict_')
    } for message in annotated if message.get('worktree_conflict_trigger')]
    revision = int(hashlib.sha1(repr((result.get('revision'), groups)).encode('utf-8')).hexdigest()[:12], 16)
    return dict(result, messages=annotated, revision=revision)


def with_system_trigger_messages(board, session_id, result):
    messages = result.get('messages') or []
    projected = turn_triggers.project_system_trigger_messages(board, session_id, messages)
    if projected is messages:
        return result
    changes = [(index, message) for index, (before, message) in enumerate(zip(messages, projected))
               if message is not before]
    if not changes:
        return result
    encoded = json.dumps((result.get('revision'), changes), sort_keys=True, separators=(',', ':')).encode('ascii')
    revision = int(hashlib.sha1(encoded).hexdigest()[:12], 16)
    return dict(result, messages=projected, revision=revision)


def human_outbox_messages(board, session_id, messages):
    """Match the outbox against human inputs, including in unprojected host logs."""
    candidates = [message for message in messages if turn_triggers.is_human_user_message(message)
                  and not (is_worktree_conflict_trigger(message) or _is_post_deploy_report_trigger(message))]
    projected = turn_triggers.project_system_trigger_messages(board, session_id, candidates)
    return [message for message in projected if turn_triggers.is_human_user_message(message)]


def outbox_reconcile_messages(board, session_id, messages):
    """Keep human inputs and exact automatic receipts, excluding silent plumbing."""
    candidates = [message for message in messages
                  if isinstance(message, dict)
                  and (turn_triggers.is_human_user_message(message) or message.get('kind') == 'system_trigger')
                  and not (is_worktree_conflict_trigger(message) or _is_post_deploy_report_trigger(message))]
    projected = turn_triggers.project_system_trigger_messages(board, session_id, candidates)
    return [message for message in projected
            if turn_triggers.is_human_user_message(message) or message.get('kind') == 'system_trigger']


def transcript_prefix_sig(messages):
    """Deterministic prefix signature matching dashboard JS `prefixSig` (UTF-16 code unit length)."""
    total_len = 0
    tags = []
    for m in messages:
        if not isinstance(m, dict):
            tags.append('')
            continue
        text = m.get('text') or ''
        if isinstance(text, str):
            total_len += len(text.encode('utf-16-le')) // 2
        role = (m.get('role') or '')[:1]
        src = (m.get('reply_source') or '')[:1]
        phase = (m.get('phase') or '')[:1]
        tags.append(role + src + phase)
    return f"{len(messages)}:{total_len}:{','.join(tags)}"


def transcript_since(data, since):
    """Only what a browser holding `since` messages lacks.

    Earlier turns never change, but the latest turn's final-answer phase and
    next-step box are settled again as it grows, so the reply restarts at the
    last turn boundary the browser already has. `start` tells it where to splice,
    and `prefix_sig` verifies `messages[:start]` has not shifted (e.g. from an
    earlier CLI continuation splice).
    """
    messages = data.get('messages') or []
    if any(message.get('worktree_conflict_child')
           or message.get('kind') in {'worktree_deploy_event', 'worktree_integration_event'} for message in messages):
        return data
    try:
        since = int(since)
    except (TypeError, ValueError):
        return data
    if since <= 0 or since > len(messages):
        return data
    start = 0
    for index in range(since - 1, -1, -1):
        if turn_triggers.is_turn_boundary_message(messages[index]):
            start = index
            break
    return dict(
        data,
        messages=messages[start:],
        start=start,
        total=len(messages),
        prefix_sig=transcript_prefix_sig(messages[:start]),
    )


def _read_host_transcript(board, session_id, provider):
    if provider == 'trae':
        from tatai.core.turn_metrics import attach_turn_metrics
        result = session_hosts.transcript(session_id)
        task = _session_task(board, session_id)
        open_turn = bool(task.get('status') == 'running')
        msgs = [dict(m) for m in (result.get('messages') or []) if isinstance(m, dict)]
        cur_metrics, mrev = attach_turn_metrics(
            msgs,
            open_turn=open_turn,
            fallback_turn_started_at=task.get('turn_started_at') or task.get('prompt_at'),
            fallback_last_duration_ms=task.get('last_turn_duration_ms'),
        )
        result = dict(result, messages=msgs, revision=int(result.get('revision') or 0) + mrev)
        if cur_metrics:
            result['current_turn_metrics'] = cur_metrics
    elif provider == 'claude':
        result = read_claude_transcript(board, session_id)
    elif provider == 'antigravity':
        result = read_antigravity_transcript(board, session_id)
    else:
        result = _read_codex_transcript(board, session_id)
    return result


def _session_task(board, session_id, *, single_model=False):
    if not isinstance(vars(board).get('sessions'), dict):
        return {}
    if single_model:
        from tatai.core import teams
        from tatai.core.followup_state import single_model_task_view

        targets = {session_id: teams.resolve_single_model_target(session_id)}
    with board.lock:
        task = board.sessions.get(session_id) or {}
        if single_model and task:
            return single_model_task_view(board, task, single_targets=targets)[1]
        return dict(task)


def _host_snapshot_stamp(board, session_id):
    return raw_transcript_cache_stamp(board, _session_task(board, session_id))


def read_raw_host_transcript(board, session_id):
    """Read a native transcript, including a worker whose team root is the same session."""
    with _session_transcript_lock(board, session_id):
        stamp = _host_snapshot_stamp(board, session_id)
        cached = get_transcript_snapshot(board, 'host', session_id, stamp)
        if cached is not None:
            result = cached['result']
            with _transcript_lock(board):
                if cached['image_entry'] is not None:
                    board.transcripts[session_id] = cached['image_entry']
        else:
            provider = session_hosts.owner(session_id)['provider']
            result = _read_host_transcript(board, session_id, provider)
            if stamp is not None:
                wire_stamp = content_stamp(board, _session_task(board, session_id), include_outbox=False)
                if stamp == _host_snapshot_stamp(board, session_id):
                    with _transcript_lock(board):
                        image_entry = vars(board).get('transcripts', {}).get(session_id)
                    put_transcript_snapshot(board, 'host', session_id, stamp, result,
                                            image_entry=image_entry, content_stamp=wire_stamp)
    if followup_outbox.has_unlanded(session_id):
        followup_outbox.reconcile(session_id, outbox_reconcile_messages(board, session_id, result.get('messages') or []))
    result = dict(result, messages=list(result['messages']))
    if 'current_turn_metrics' in result:
        result['current_turn_metrics'] = dict(result['current_turn_metrics'])
    return result


def _read_session_transcript(board, session_id, *, ledger_only, include_question_cards):
    from tatai.core import teams
    if ledger_only or teams.has_team_history(session_id):
        from tatai.core import team_orchestrator
        return team_orchestrator.read_team_transcript(
            board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
            project_triggers=False,
        )
    return read_raw_host_transcript(board, session_id)


def _deployment_event(entry, state, task, post_deploy):
    title, text = {
        'queued': ('主干部署排队中', '已合回主干，等待主仓空闲后启动部署。'),
        'running': ('主干部署中', '已合回主干，正在主仓执行部署。'),
        'completed': ('主干部署完成', '主干部署会话已结束。'),
        'blocked': ('主干部署受阻', '主干部署未完成，请核对部署结果。'),
    }[state]
    stamp = (post_deploy or {}).get('at')
    if state in {'completed', 'blocked'}:
        stamp = max(stamp or 0, entry.get('at') or 0, task.get('completed_at') or 0,
                    task.get('last_activity_at') or task.get('updated_at') or 0)
    if not stamp:
        stamp = entry.get('request_at') if state == 'queued' else entry.get('started_at')
    return {
        'role': 'event', 'kind': 'worktree_deploy_event', 'phase': 'event', 'event_state': state,
        'target_branch': entry.get('target_branch'), 'merged_commit': entry.get('merged_commit'),
        'deploy_session_id': entry.get('session_id') or entry.get('deploy_session_id'),
        'title': title, 'text': (entry.get('message') or text) if state == 'blocked' else text,
        'post_deploy_commit': post_deploy, 'timestamp': stamp or entry.get('at') or entry.get('request_at'),
    }


def _timestamped_messages(messages, sid, *, since=0):
    stamp = since
    for message in messages:
        stamp = parse_timestamp_seconds(message.get('timestamp')) or stamp
        yield stamp, sid, message


def _timeline_messages(rows, session_id, image_sources):
    messages = []
    for index, (_, source, message) in enumerate(sorted(rows, key=lambda row: row[0])):
        images = []
        for image_index, image in enumerate(message.get('images') or []):
            match = re.fullmatch(r'/api/sessions/([0-9a-f-]{36})/images/(\d+)/(\d+)', image.get('url', ''))
            if match and match[1] == source:
                if image_sources is not None:
                    image_sources[index, image_index] = (source, int(match[2]), int(match[3]))
                image = dict(image, url=f'/api/sessions/{session_id}/images/{index}/{image_index}')
            images.append(image)
        messages.append(dict(message, images=images) if images else message)
    return messages


def _integrator_batch_sources(batch, latest_title):
    implicit_by_merge = {
        (source.get('session_id'), source.get('merged_commit')): source['implicit']
        for source in batch.get('sources') or []
        if isinstance(source, dict) and isinstance(source.get('implicit'), bool)
    }
    sources = []
    for source in batch.get('source_sessions') or []:
        if isinstance(source, dict):
            sid, commit = source.get('session_id'), source.get('merged_commit')
            source = dict(source)
            if title := latest_title(sid):
                source['title'] = title
            if source.get('implicit') is None and (sid, commit) in implicit_by_merge:
                source['implicit'] = implicit_by_merge[sid, commit]
        sources.append(source)
    return sources


def _integrator_transcript(board, row, visited, include_question_cards, image_sources):
    sid = row['session_id']
    titles = {}

    def latest_title(source_sid):
        if source_sid not in titles:
            with board.lock:
                task = board.sessions.get(source_sid) or {}
                titles[source_sid] = task.get('custom_title') or task.get('title')
        return titles[source_sid]

    events = []
    for stored in row['meta'].get('events', []):
        event = {**stored, 'role': 'event', 'kind': 'worktree_integration_event', 'event_kind': stored['kind'],
                 'phase': 'event', 'timestamp': stored['at'], 'text': stored['message']}
        if title := latest_title(stored.get('source_session_id')):
            event['source_title'] = title
        events.append(event)
    rows = []
    revisions = []
    live_metrics = None
    states = {'queued': 'queued', 'started': 'running', 'settled': 'completed', 'blocked': 'blocked'}
    for batch in row['meta'].get('batches', []):
        child_sid = batch['run_session_id']
        batch_kind = batch.get('kind') or 'deploy'
        fields = {key: batch[key] for key in (
            'batch_id', 'batch_seq', 'batch_size', 'target_branch', 'target_commit',
        )}
        base = {**fields, 'role': 'event', 'kind': 'worktree_deploy_event', 'phase': 'event',
                'deploy_session_id': child_sid, 'source_sessions': _integrator_batch_sources(batch, latest_title),
                'batch_kind': batch_kind, 'pre_deploy_sync': batch.get('pre_deploy_sync'),
                'error_detail': batch.get('error_detail'), 'skip_remote_sync_once': bool(batch.get('skip_remote_sync_once')),
                'target_batch_id': batch.get('target_batch_id'), 'target_batch_seq': batch.get('target_batch_seq'),
                'user_prompt': batch.get('user_prompt'), 'dismissed': bool(batch.get('dismissed')),
                'dismissed_at': batch.get('dismissed_at')}
        if batch['started_at'] or batch['state'] == 'queued':
            events.append({
                **base, 'event_state': 'running' if batch['started_at'] else 'queued',
                'timestamp': batch['started_at'] or batch['queued_at'],
                'text': (batch['message'] if batch['state'] == 'queued' else None) or (
                    '正在准备或执行主仓排查' if batch_kind == 'troubleshoot' else '正在准备或执行主干部署'
                ),
            })
        if batch['completed_at']:
            events.append({
                **base, 'event_state': states[batch['state']], 'timestamp': batch['completed_at'],
                'text': batch['message'], 'post_deploy_commit': batch['post_deploy_commit'],
            })
        if not child_sid or child_sid in visited:
            continue
        child = read_transcript(board, child_sid, include_question_cards=include_question_cards, _visited=visited)
        child_messages = child.get('messages') or []
        revisions.append((child_sid, child.get('revision'), len(child_messages)))
        if child_sid == row['active_run_session_id']:
            live_metrics = child.get('current_turn_metrics')
        replaced_prompt = False
        for stamp, source, message in _timestamped_messages(
            child_messages, child_sid, since=batch['started_at'] or batch['queued_at'],
        ):
            if message.get('role') == 'user':
                prompt = editable_prompt(message.get('text') or '').lstrip()
                if batch_kind == 'deploy' and prompt.startswith('【Tower 主干部署】'):
                    continue
                if batch_kind == 'troubleshoot' and not replaced_prompt and prompt.startswith('【Tower 受阻排查】'):
                    replaced_prompt = True
                    if not batch.get('user_prompt'):
                        continue
                    message = {**message, 'text': batch['user_prompt']}
            rows.append((stamp, source, {
                **message, 'worktree_deploy_child': True, 'worktree_deploy_branch': batch['target_branch'],
                'worktree_deploy_session_id': child_sid, 'worktree_deploy_group': f'deploy:{child_sid}',
                'batch_id': batch['batch_id'], 'batch_seq': batch['batch_seq'], 'batch_kind': batch_kind,
            }))
    rows.extend(_timestamped_messages(events, sid))
    result = {
        'messages': _timeline_messages(rows, sid, image_sources),
        'revision': int(hashlib.sha1(repr((revisions, events)).encode('utf-8')).hexdigest()[:12], 16),
    }
    if live_metrics:
        result['current_turn_metrics'] = live_metrics
    return result


def read_transcript(board, session_id, *, ledger_only=False, include_question_cards=False,
                    _visited=None, _image_sources=None):
    from tatai.core import teams, worktree_integrator
    from tatai.web.handlers import worktree

    visited = set() if _visited is None else _visited
    if session_id in visited:
        return {'messages': [], 'revision': 0}
    visited.add(session_id)
    if integrator := worktree_integrator.integrator_row(board, session_id):
        return _integrator_transcript(board, integrator, visited, include_question_cards, _image_sources)
    result = _read_session_transcript(
        board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
    )
    result = _with_worktree_conflict_messages(board, session_id, result)
    messages = result.get('messages') or []
    visible = []
    changed = False
    for message in messages:
        if _is_post_deploy_report_trigger(message):
            changed = True
            continue
        if _has_deploy_callback_tag(message):
            text = message['text']
            cleaned = strip_worktree_deploy_callback_cancel(text)
            if cleaned != text:
                message = {**message, 'text': cleaned}
                changed = True
        if _has_hallucinated_turn_tail(message):
            from tatai.core import teams
            message = {**message, 'text': teams.strip_hallucinated_turn_tail(message['text'])}
            changed = True
        visible.append(message)
    if changed:
        result = dict(result, messages=visible)
    result = with_system_trigger_messages(board, session_id, result)
    record = worktree.deployment_records(board).get(session_id)
    if not record:
        return result
    handoff = record['meta'].get('deploy_handoff') or {}
    if handoff.get('integrator_session_id'):
        handoff = {}
    children = worktree._record_children(board, record)
    if not handoff and not children:
        return result
    with board.lock:
        child_tasks = {entry['session_id']: dict(board.sessions.get(entry['session_id']) or {}) for entry in children}
    active_sid = worktree._active_deploy_child(board, children)
    state = worktree._deploy_status(board, handoff, active_sid)

    rows = list(_timestamped_messages(result.get('messages') or [], session_id))
    revisions = [result.get('revision')]
    events = []
    live_metrics = None
    handoff_sid = handoff.get('deploy_session_id')
    if not handoff_sid and (launch_id := handoff.get('launch_id')):
        handoff_sid = next((entry['session_id'] for entry in children if entry.get('launch_id') == launch_id), None)
    for entry in children:
        sid = entry['session_id']
        if sid in visited:
            continue
        task = child_tasks[sid]
        child_state = state if sid == handoff_sid else (
            'running' if sid == active_sid else 'blocked' if entry.get('state') == 'blocked' else 'completed'
        )
        post_deploy = entry.get('post_deploy_commit')
        if sid == handoff_sid:
            post_deploy = post_deploy or record['meta'].get('post_deploy_commit')
        events.append(_deployment_event(entry, child_state, task, post_deploy))
        if not task and not teams.has_team_history(sid):
            continue
        child = read_transcript(board, sid, ledger_only=not task,
                                include_question_cards=include_question_cards, _visited=visited)
        revisions.append((sid, child.get('revision'), len(child.get('messages') or [])))
        if sid == active_sid:
            live_metrics = child.get('current_turn_metrics')
        first_user = True
        for stamp, source, message in _timestamped_messages(
            child.get('messages') or [], sid, since=entry.get('started_at') or entry.get('request_at') or 0,
        ):
            if first_user and message.get('role') == 'user':
                first_user = False
                prompt = editable_prompt(message.get('text') or '').lstrip()
                if prompt.startswith('【Tower 主干部署】'):
                    continue
            rows.append((stamp, source, {
                **message, 'worktree_deploy_child': True, 'worktree_deploy_branch': entry.get('target_branch'),
                'worktree_deploy_session_id': sid, 'worktree_deploy_group': f'deploy:{sid}',
            }))
    if handoff and not handoff_sid:
        events.append(_deployment_event(handoff, state, {}, handoff.get('post_deploy_commit')))
    rows.extend(_timestamped_messages(events, session_id))
    messages = _timeline_messages(rows, session_id, _image_sources)
    revision = int(hashlib.sha1(repr((revisions, events)).encode('utf-8')).hexdigest()[:12], 16)
    result = dict(result, messages=messages, revision=revision)
    parent_running = _session_task(board, session_id, single_model=True).get('status') == 'running'
    if state in {'queued', 'running'} and not parent_running:
        result.pop('current_turn_metrics', None)
        if live_metrics:
            result['current_turn_metrics'] = live_metrics
    return result


def cached_transcript_snapshot(board, session_id, *, has_history, ledger_only=False, include_question_cards=False):
    """Look up response metadata without reading native logs or the team ledger."""
    from tatai.core.worktree_integrator import integrator_row
    from tatai.web.handlers.worktree import deployment_records

    # Host and team snapshots do not include deployment timelines.
    if integrator_row(board, session_id) or session_id in deployment_records(board):
        return None
    if has_history or ledger_only:
        from tatai.core.team_orchestrator import cached_team_transcript
        snapshot = cached_team_transcript(
            board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
        )
    else:
        snapshot = get_transcript_snapshot(board, 'host', session_id, _host_snapshot_stamp(board, session_id))
    if snapshot:
        result = snapshot['result']
        messages = result['messages']
        if any(
            is_worktree_conflict_trigger(message) or _is_post_deploy_report_trigger(message)
            or _has_deploy_callback_tag(message) or _has_hallucinated_turn_tail(message) for message in messages
        ):
            return None
        # Human follow-ups also have request IDs. Validate candidates against
        # the trigger stores before bypassing an otherwise reusable snapshot.
        if (turn_triggers.has_potential_system_trigger(messages)
                and with_system_trigger_messages(board, session_id, result) is not result):
            return None
    return snapshot


def warm_transcript_cache(board, session_id):
    view = _session_task(board, session_id, single_model=True)
    if view.get('status') != 'completed':
        return None
    stamp = content_stamp(board, view)
    native_stamp = _host_snapshot_stamp(board, session_id)
    result = read_transcript(board, session_id, include_question_cards=True)
    # The first read can discover a transcript path, or race the final log append.
    view = _session_task(board, session_id, single_model=True)
    if view.get('status') == 'completed' and (
        content_stamp(board, view) != stamp or _host_snapshot_stamp(board, session_id) != native_stamp
    ):
        result = read_transcript(board, session_id, include_question_cards=True)
    return result


def queue_transcript_prewarm(board, session_id):
    with _transcript_lock(board):
        state = vars(board).get('_transcript_prewarm')
        if state is None:
            state = board._transcript_prewarm = (Queue(maxsize=16), set())
            threading.Thread(target=_run_transcript_prewarm, args=(board, *state),
                             name='transcript-prewarm', daemon=True).start()
        jobs, pending = state
        if session_id not in pending:
            try:
                jobs.put_nowait(session_id)
            except Full:
                return
            pending.add(session_id)


def _run_transcript_prewarm(board, jobs, pending):
    while True:
        session_id = jobs.get()
        # Allow one new job for this session if its stamp changes during the read.
        with _transcript_lock(board):
            pending.discard(session_id)
        try:
            warm_transcript_cache(board, session_id)
        except Exception:
            # Native logs and workers can disappear between queueing and reading.
            pass
        finally:
            jobs.task_done()


def read_transcript_image(board, session_id, message_index, image_index, *, include_question_cards=False,
                          _visited=frozenset()):
    from tatai.core.worktree_integrator import integrator_row
    from tatai.web.handlers.worktree import deployment_records

    if session_id in _visited:
        return None
    if integrator_row(board, session_id) or session_id in deployment_records(board):
        sources = {}
        read_transcript(board, session_id, include_question_cards=include_question_cards, _image_sources=sources)
        source = sources.get((message_index, image_index))
        if source is None:
            return None
        if source[0] != session_id:
            return read_transcript_image(board, *source, include_question_cards=include_question_cards,
                                         _visited=_visited | {session_id})
        _, message_index, image_index = source
    from tatai.core import teams
    if teams.has_team_history(session_id):
        from tatai.core import team_orchestrator
        native_images = {}
        team_orchestrator.read_team_transcript(
            board, session_id, native_images=native_images, include_question_cards=include_question_cards,
        )
        entry = native_images.get((message_index, image_index))
        if entry is None:
            return None
        session_id, message_index, image_index = entry
    with _session_transcript_lock(board, session_id):
        read_raw_host_transcript(board, session_id)
        with _transcript_lock(board):
            cache = board.transcripts.get(session_id)
            location = cache['images'].get((message_index, image_index)) if cache else None
            fallback_path = cache['path'] if cache else None
    if location is None:
        return None
    if isinstance(location, dict) and location.get('kind') == 'file':
        return read_saved_image(location)
    if isinstance(location, tuple) and location[0] == 'claude':
        if len(location) == 4:
            (_, claude_path, line, part_index) = location
        else:
            claude_path, line, part_index = fallback_path, location[1], location[2]
        return claude_sessions.read_image(claude_path, line, part_index) if claude_path else None
    if isinstance(location, tuple) and location[0] == 'antigravity':
        return antigravity_sessions.read_image(location[1], location[2])
    if isinstance(location, tuple) and location[0] == 'codex':
        (_, codex_path, offset, length, part_index) = location
    else:
        codex_path = fallback_path
        (offset, length, part_index) = location
    if codex_path is None or length > 20 * 1024 * 1024:
        return None
    try:
        with Path(codex_path).open('rb') as stream:
            stream.seek(offset)
            record = json.loads(stream.read(length))
        part = record['payload']['content'][part_index]
        url = part.get('image_url', '')
        match = re.match('^data:(image/(?:png|jpeg|webp|gif));base64,', url)
        if not match:
            return None
        raw = base64.b64decode(url[match.end():], validate=True)
        return (match.group(1), raw) if len(raw) <= 15 * 1024 * 1024 else None
    except (OSError, ValueError, KeyError, IndexError, TypeError, binascii.Error):
        return None
