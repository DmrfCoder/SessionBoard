"""A session's transcript as the browser sees it, whichever host it belongs to.

Dispatches to the host readers in tatai.hosts.*.transcript; until the host
adapter interface exists (M1-4) this module imports them directly.
"""
from ast import literal_eval
import base64
import binascii
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from queue import Full, Queue
import re
import threading
import zlib

import antigravity_sessions
import claude_sessions
import followup_outbox
from inline_images import read_saved_image
import session_hosts

from tatai.core import turn_triggers, transcript_tail_store
from tatai.core.events import _worktree_snapshot, content_stamp, raw_transcript_cache_stamp
from tatai.core.prompts import editable_prompt
from tatai.core.transcript_cache import (
    _session_transcript_lock, _transcript_lock, get_transcript_snapshot, put_transcript_snapshot,
)
from tatai.core.turn_metrics import parse_timestamp_seconds
from tatai.core.worktree_guard import (
    CANCEL_DEPLOY_CALLBACK_TAG, DEPLOY_HANDOFF_TAG, MERGE_HANDOFF_TAG, POST_DEPLOY_REPORT_TAG,
    strip_trailing_worktree_deploy_handoff_tag,
    strip_worktree_deploy_callback_cancel, strip_worktree_merge_handoff_tag,
)
from tatai.hosts.antigravity.transcript import read_antigravity_transcript
from tatai.hosts.claude.transcript import read_claude_transcript
from tatai.hosts.codex.transcript import _read_codex_transcript
from tatai.storage import db, wal_keeper

WORKTREE_CONFLICT_PROMPT = '【Tower 内部任务】解冲突并复测'
_TAIL_CONTRACT_VERSION = 2
_POST_DEPLOY_REPORT_TRIGGER = re.compile(rf'(?m)^<{POST_DEPLOY_REPORT_TAG}(?=[\s>])')


def _is_post_deploy_report_trigger(message):
    return message.get('role') == 'user' and bool(_POST_DEPLOY_REPORT_TRIGGER.search(message.get('text') or ''))


def _has_worktree_control_tag(message):
    text = message.get('text')
    if message.get('role') != 'assistant' or not isinstance(text, str):
        return False
    lowered = text.lower()
    return (CANCEL_DEPLOY_CALLBACK_TAG in lowered or MERGE_HANDOFF_TAG in lowered
            or DEPLOY_HANDOFF_TAG in lowered)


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
    snapshot = _worktree_snapshot(board, store)
    records = None if snapshot is None else snapshot['worktrees']
    by_id, _ = worktree._bound_records(store, records=records)
    record = by_id.get(session_id) or {}
    if not record.get('managed_by_tower') or worktree._record_sid(record) != session_id:
        return []
    attempts = []
    for job in _conflict_jobs(store, snapshot, record['session_id']):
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
    if not changes and len(messages) == len(projected):
        return result
    encoded = json.dumps((result.get('revision'), len(projected), changes), sort_keys=True, separators=(',', ':')).encode('ascii')
    revision = int(hashlib.sha1(encoded).hexdigest()[:12], 16)
    return dict(result, messages=projected, revision=revision)


def human_outbox_messages(board, session_id, messages):
    """Match the outbox against human inputs, including in unprojected host logs."""
    candidates = [message for message in messages if turn_triggers.is_human_user_message(message)
                  and not (is_worktree_conflict_trigger(message) or _is_post_deploy_report_trigger(message))]
    projected = turn_triggers.project_system_trigger_messages(board, session_id, candidates, silent_watch_turns=False)
    return [message for message in projected if turn_triggers.is_human_user_message(message)]


def outbox_reconcile_messages(board, session_id, messages):
    """Keep human inputs and exact automatic receipts, excluding silent plumbing."""
    candidates = [message for message in messages
                  if isinstance(message, dict)
                  and (turn_triggers.is_human_user_message(message) or message.get('kind') == 'system_trigger')
                  and not (is_worktree_conflict_trigger(message) or _is_post_deploy_report_trigger(message))]
    projected = turn_triggers.project_system_trigger_messages(board, session_id, candidates, silent_watch_turns=False)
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


def _signature_bool(value, *, absent='0'):
    return '1' if value is True else '0' if value is False else absent


def transcript_prefix_sig_v2(messages):
    """Fingerprint the reusable prefix with the v2 wire field order."""
    total_utf16_len = 0
    rows = []
    for message in messages:
        m = message if isinstance(message, dict) else {}
        text = m.get('text')
        text = text if isinstance(text, str) else ''
        total_utf16_len += len(text.encode('utf-16-le')) // 2
        images, steps = m.get('images'), m.get('tool_steps')
        commit, trigger, team = m.get('post_deploy_commit'), m.get('trigger'), m.get('team_meta')
        team = team if isinstance(team, dict) else {}
        attempt = m.get('worktree_conflict_attempt')
        row = '\x1f'.join((
            str(m.get('role') or ''),
            str(m.get('reply_source') or ''),
            str(m.get('phase') or ''),
            str(m.get('kind') or ''),
            str(m.get('request_id') or ''),
            str(len(images)) if isinstance(images, list) else '0',
            str(len(steps)) if isinstance(steps, list) else '0',
            _signature_bool(m.get('asks_question')),
            _signature_bool(m.get('worktree_conflict_child')),
            str(m.get('worktree_conflict_state') or ''),
            _signature_bool(m.get('worktree_conflict_manual')),
            str(attempt) if attempt is not None else '',
            _signature_bool(m.get('worktree_deploy_child')),
            str(m.get('event_state') or ''),
            str(m.get('event_kind') or ''),
            _signature_bool(m.get('dismissed')),
            f"{commit.get('status') or ''}/{commit.get('commit') or ''}" if isinstance(commit, dict) else '',
            str(trigger.get('kind') or '') if isinstance(trigger, dict) else '',
            str(team.get('kind') or ''),
            str(team.get('role_id') or ''),
            _signature_bool(team.get('is_intermediate'), absent=''),
            str(team.get('status') or ''),
            _signature_bool(team.get('resolved'), absent=''),
            str(team.get('gate_verdict') or ''),
            str(team.get('checkpoint_kind') or ''),
            str(team.get('alert_id') or ''),
            str(team.get('alert_state') or team.get('resolution') or ''),
            text,
        ))
        if isinstance(m.get('inline_images'), list) and m['inline_images']:
            inline_part = ','.join(
                f"{str(ref.get('source') or '')}\x1d{str(ref.get('url') or '')}"
                for ref in m['inline_images'] if isinstance(ref, dict)
            )
            if inline_part:
                row += '\x1f' + 'ii:' + inline_part
        rows.append(row)
    payload = '\x1e'.join(rows).encode('utf-8')
    forward = zlib.crc32(payload) & 0xFFFFFFFF
    reverse = zlib.crc32(payload[::-1]) & 0xFFFFFFFF
    return f'v2:{len(messages)}:{total_utf16_len}:{forward:08x}:{reverse:08x}'


def _window_turn_boundary(message):
    return turn_triggers.is_turn_boundary_message(message) or (
        isinstance(message, dict) and (message.get('kind') == 'mode_divider'
        or turn_triggers._team_meta(message).get('kind') == 'mode_divider'))


def _team_incremental_start(messages, index, *, include_previous=True):
    if not include_previous:
        # Keep the pv=2 replay offsets exactly as published.
        while index > 0:
            message = messages[index]
            if not isinstance(message, dict) or (
                    turn_triggers._team_meta(message).get('kind') != 'role_live'
                    and message.get('worktree_conflict_state') != 'running'
                    and message.get('event_state') not in {'queued', 'running'}):
                break
            index -= 1
        previous = index
        while (previous > 0 and isinstance(messages[previous], dict)
               and turn_triggers._team_meta(messages[previous]).get('kind') == 'system'):
            previous -= 1
        if isinstance(messages[previous], dict) and turn_triggers._team_meta(messages[previous]).get('kind') == 'role_reply':
            return previous
        return index
    # Live rows disappear at landing; adjacent replies can change classification.
    while index > 0:
        message = messages[index]
        if _window_turn_boundary(message) or not isinstance(message, dict):
            break
        if (turn_triggers._team_meta(message).get('kind') not in {'role_live', 'system'}
                and message.get('worktree_conflict_state') != 'running'
                and message.get('event_state') not in {'queued', 'running'}):
            break
        index -= 1
    message = messages[index]
    if isinstance(message, dict) and not _window_turn_boundary(message):
        kind = turn_triggers._team_meta(message).get('kind')
        if kind in {'handoff', 'gate', 'role_reply'}:
            previous = index - 1
            while previous >= 0 and not _window_turn_boundary(messages[previous]):
                candidate = messages[previous]
                if not isinstance(candidate, dict):
                    break
                previous_kind = turn_triggers._team_meta(candidate).get('kind')
                if previous_kind == 'system':
                    previous -= 1
                    continue
                if previous_kind == 'role_reply':
                    index = previous
                break
    return index


def _is_folded_process_message(message):
    """Match the conversation renderer's collapsed process records."""
    if not isinstance(message, dict):
        return False
    if message.get('watch_silent_in_progress') is True or message.get('kind') == 'compaction':
        return True
    if message.get('worktree_conflict_child') is True or message.get('worktree_deploy_child') is True:
        return True
    meta = message.get('team_meta')
    meta = meta if isinstance(meta, dict) else {}
    team_kind = meta.get('kind')
    checkpoint_kind = meta.get('checkpoint_kind') or message.get('checkpoint_kind')
    visible_kinds = {'design_confirm', 'mode_divider', 'user_confirmation', 'error',
                     'worktree_deploy_event', 'worktree_integration_event', 'async_review_alert',
                     'stage_duration_notice', 'stage_budget_bypassed', 'l4_archive_blocked',
                     'probe_wait_start', 'probe_wait_done', 'system_trigger'}
    kinds = (message.get('kind'), team_kind)
    if (message.get('role') == 'user' or message.get('asks_question')
            or any(kind in visible_kinds for kind in kinds)
            or ('checkpoint' in kinds and checkpoint_kind != 'service_restart')):
        return False
    if team_kind == 'checkpoint' and checkpoint_kind == 'service_restart':
        return True
    if team_kind in {'handoff', 'plan', 'system', 'probe_wait_rejected'}:
        return True
    if team_kind == 'gate' and (meta.get('gate_verdict') or message.get('gate_verdict')) in {'PASS', 'REJECT'}:
        return True
    if team_kind == 'role_live' and (message.get('phase') != 'final_answer' or meta.get('is_intermediate') is True):
        return True
    if (not team_kind or team_kind == 'role_reply') and meta.get('is_intermediate') is True:
        return True
    return message.get('role') == 'assistant' and (
        message.get('tool_only') is True or
        (message.get('phase') not in (None, '', 'final_answer') and not team_kind))


def _bounded_window_start(messages, end, size, max_size, *, visible_floor=False):
    start = max(0, end - size)
    if start == end:
        return start
    for index in range(start, max(0, end - max_size) - 1, -1):
        if _window_turn_boundary(messages[index]):
            start = index
            break
    if visible_floor:
        visible = sum(not _is_folded_process_message(m) for m in messages[start:end])
        min_visible = min(size, 6)
        if visible < min_visible and start > 0:
            lower = max(0, end - max(max_size, min(size * 6, 240)))
            while start > lower and visible < min_visible:
                start -= 1
                visible += not _is_folded_process_message(messages[start])
            for index in range(start, lower - 1, -1):
                if _window_turn_boundary(messages[index]):
                    start = index
                    break
    return start


def transcript_tail_window(data, tail, *, max_tail=None, align_turn=True):
    """Return a bounded latest window without slicing off a nearby turn boundary."""
    messages = data.get('messages') or []
    total = len(messages)
    tail = max(1, int(tail))
    visible_floor = max_tail is None
    max_tail = min(max(tail * 2, tail), 120) if max_tail is None else max(tail, int(max_tail))
    start = (_bounded_window_start(messages, total, tail, max_tail, visible_floor=visible_floor) if align_turn
             else max(0, total - tail))
    return dict(data, messages=messages[start:], start=start, window_start=start,
                total=total, has_more=start > 0, window_reset=True)


def transcript_before_page(data, before, limit, *, max_limit=None):
    """Page backwards; the signature binds the page to the retained window."""
    messages = data.get('messages') or []
    total = len(messages)
    end = min(total, max(0, int(before)))
    limit = max(1, int(limit))
    visible_floor = max_limit is None
    max_limit = min(max(limit * 2, limit), 120) if max_limit is None else max(limit, int(max_limit))
    start = _bounded_window_start(messages, end, limit, max_limit, visible_floor=visible_floor)
    return dict(data, page=True, messages=messages[start:end], start=start, end=end,
                total=total, has_more=start > 0,
                next_anchor_sig=transcript_prefix_sig_v2(messages[end:min(total, end + 3)]))


def transcript_window_since(data, since, *, window_start=0, max_delta=None,
                            tail_fallback=None, protocol_version=3):
    """Replay only the changed suffix, resetting stale windows in the same response."""
    messages = data.get('messages') or []
    total = len(messages)
    since = max(0, int(since))
    window_start = max(0, int(window_start))
    anchor = min(since, total)
    start = 0
    if anchor:
        last = messages[anchor - 1]
        if isinstance(last, dict) and isinstance(last.get('team_meta'), dict):
            start = _team_incremental_start(messages, anchor - 1)
        else:
            for index in range(anchor - 1, -1, -1):
                if _window_turn_boundary(messages[index]):
                    start = index
                    break
    if (window_start > total or start < window_start
            or (max_delta is not None and total - start > max_delta)):
        if tail_fallback is not None and tail_fallback > 0:
            return transcript_tail_window(data, tail_fallback, align_turn=protocol_version >= 3)
    result = dict(data, messages=messages[start:], start=start, window_start=window_start,
                  total=total, has_more=window_start > 0,
                  window_sig=transcript_prefix_sig_v2(messages[window_start:start]))
    if window_start == 0:
        result.update(prefix_sig=transcript_prefix_sig(messages[:start]),
                      prefix_sig_v2=transcript_prefix_sig_v2(messages[:start]))
    return result


def transcript_since(data, since, *, protocol_version=1):
    """Return a replayable suffix and the signature of the prefix to keep."""
    messages = data.get('messages') or []
    if protocol_version < 2 and any(
        message.get('worktree_conflict_child')
        or message.get('kind') in {'worktree_deploy_event', 'worktree_integration_event'} for message in messages
    ):
        return data
    try:
        since = int(since)
    except (TypeError, ValueError):
        return data
    if since <= 0 or since > len(messages):
        return data
    last = messages[since - 1]
    if protocol_version >= 2 and isinstance(last, dict) and isinstance(last.get('team_meta'), dict):
        start = _team_incremental_start(messages, since - 1, include_previous=protocol_version >= 3)
    else:
        start = 0
        for index in range(since - 1, -1, -1):
            if turn_triggers.is_turn_boundary_message(messages[index]):
                start = index
                break
    prefix = messages[:start]
    result = dict(
        data,
        messages=messages[start:],
        start=start,
        total=len(messages),
        prefix_sig=transcript_prefix_sig(prefix),
    )
    if protocol_version >= 2:
        result['prefix_sig_v2'] = transcript_prefix_sig_v2(prefix)
    return result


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
            try:
                owner_provider = session_hosts.owner(session_id).get('provider')
            except Exception:
                owner_provider = None
            task_provider = _session_task(board, session_id).get('provider')
            if owner_provider and (owner_provider != 'codex' or not task_provider or task_provider == 'codex'):
                provider = owner_provider
            else:
                provider = task_provider or 'codex'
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


def _read_session_transcript(board, session_id, *, ledger_only, include_question_cards, copy_result):
    from tatai.core import teams
    if ledger_only or teams.has_team_history(session_id):
        from tatai.core import team_orchestrator
        return team_orchestrator.read_team_transcript(
            board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
            project_triggers=False, copy_result=copy_result,
        )
    return read_raw_host_transcript(board, session_id)


def _deployment_commit_for_timeline(receipt):
    # Stored receipts use state. Expose it under the v2 signature's status
    # field as well so an in-place transition can invalidate an old prefix.
    if isinstance(receipt, dict) and 'state' in receipt and 'status' not in receipt:
        return dict(receipt, status=receipt['state'])
    return receipt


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
        'post_deploy_commit': _deployment_commit_for_timeline(post_deploy),
        'timestamp': stamp or entry.get('at') or entry.get('request_at'),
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
        inline_images = []
        inline_offset = len(images)
        for inline_index, ref in enumerate(message.get('inline_images') or []):
            if not isinstance(ref, dict):
                inline_images.append(ref)
                continue
            slot_index = inline_offset + inline_index
            match = re.fullmatch(r'/api/sessions/([0-9a-f-]{36})/images/(\d+)/(\d+)', ref.get('url', ''))
            if match and match[1] == source:
                if image_sources is not None:
                    image_sources[index, slot_index] = (source, int(match[2]), int(match[3]))
                ref = dict(ref, url=f'/api/sessions/{session_id}/images/{index}/{slot_index}')
            inline_images.append(ref)
        if images or inline_images:
            updated = dict(message)
            if images:
                updated['images'] = images
            if inline_images:
                updated['inline_images'] = inline_images
            messages.append(updated)
        else:
            messages.append(message)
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


def _integrator_source_titles(board, batches, events):
    source_ids = {event.get('source_session_id') for event in events}
    source_ids.update(source.get('session_id') for batch in batches for source in batch.get('source_sessions') or ()
                      if isinstance(source, dict))
    with board.lock:
        custom_titles = vars(board).get('custom_titles') or {}
        return {sid: custom_titles.get(sid) or task.get('custom_title') or task.get('title')
                for sid in source_ids if sid and (task := board.sessions.get(sid))}


def _integrator_transcript(board, row, visited, include_question_cards, image_sources):
    sid = row['session_id']
    batches = row['meta'].get('batches', [])
    stored_events = row['meta'].get('events', [])
    latest_title = _integrator_source_titles(board, batches, stored_events).get

    events = []
    for stored in stored_events:
        event = {**stored, 'role': 'event', 'kind': 'worktree_integration_event', 'event_kind': stored['kind'],
                 'phase': 'event', 'timestamp': stored['at'], 'text': stored['message']}
        if title := latest_title(stored.get('source_session_id')):
            event['source_title'] = title
        events.append(event)
    rows = []
    revisions = []
    live_metrics = None
    states = {'queued': 'queued', 'started': 'running', 'settled': 'completed', 'blocked': 'blocked',
              'dismissed': 'dismissed', 'superseded': 'superseded', 'canceled': 'canceled',
              'deferred_waiting': 'deferred_waiting', 'completed': 'completed', 'failed': 'failed'}
    for batch in batches:
        child_sid = batch.get('run_session_id')
        batch_kind = batch.get('kind') or 'deploy'
        fields = {key: batch.get(key) for key in (
            'batch_id', 'batch_seq', 'batch_size', 'target_branch', 'target_commit',
        )}
        base = {**fields, 'role': 'event', 'kind': 'worktree_deploy_event', 'phase': 'event',
                'deploy_session_id': child_sid, 'source_sessions': _integrator_batch_sources(batch, latest_title),
                'batch_kind': batch_kind, 'pre_deploy_sync': batch.get('pre_deploy_sync'),
                'error_detail': batch.get('error_detail'), 'skip_remote_sync_once': bool(batch.get('skip_remote_sync_once')),
                'target_batch_id': batch.get('target_batch_id'), 'target_batch_seq': batch.get('target_batch_seq'),
                'user_prompt': batch.get('user_prompt'), 'dismissed': bool(batch.get('dismissed')),
                'dismissed_at': batch.get('dismissed_at')}
        if batch.get('started_at') or batch.get('state') == 'queued':
            events.append({
                **base, 'event_state': 'running' if batch.get('started_at') else 'queued',
                'timestamp': batch.get('started_at') or batch.get('queued_at'),
                'text': (batch.get('message') if batch.get('state') == 'queued' else None) or (
                    '正在准备或执行主仓排查' if batch_kind == 'troubleshoot' else '正在准备或执行主干部署'
                ),
            })
        if batch.get('completed_at'):
            events.append({
                **base, 'event_state': states.get(batch.get('state'), str(batch.get('state') or 'completed')), 'timestamp': batch.get('completed_at'),
                'text': batch.get('message'),
                'post_deploy_commit': _deployment_commit_for_timeline(batch.get('post_deploy_commit')),
            })
        if not child_sid or child_sid in visited:
            continue
        child = read_transcript(
            board, child_sid, include_question_cards=include_question_cards, copy_result=False, _visited=visited,
            _cache_nested=batch.get('state') in {'settled', 'blocked', 'dismissed', 'superseded', 'canceled'},
        )
        child_messages = child.get('messages') or []
        revisions.append((child_sid, child.get('revision'), len(child_messages)))
        if child_sid == row['active_run_session_id']:
            live_metrics = child.get('current_turn_metrics')
        replaced_prompt = False
        for stamp, source, message in _timestamped_messages(
            child_messages, child_sid, since=batch.get('started_at') or batch.get('queued_at'),
        ):
            if message.get('role') == 'user':
                prompt = editable_prompt(message.get('text') or '').lstrip()
                if batch_kind == 'deploy' and prompt.startswith('【Tower 主干部署】'):
                    continue
                if batch_kind == 'troubleshoot' and not replaced_prompt and prompt.startswith('【Tower 受阻排查】'):
                    replaced_prompt = True
                    if not batch.get('user_prompt'):
                        continue
                    message = {**message, 'text': batch.get('user_prompt')}
            rows.append((stamp, source, {
                **message, 'worktree_deploy_child': True, 'worktree_deploy_branch': batch.get('target_branch'),
                'worktree_deploy_session_id': child_sid, 'worktree_deploy_group': f'deploy:{child_sid}',
                'batch_id': batch.get('batch_id'), 'batch_seq': batch.get('batch_seq'), 'batch_kind': batch_kind,
            }))
    rows.extend(_timestamped_messages(events, sid))
    result = {
        'messages': _timeline_messages(rows, sid, image_sources),
        'revision': int(hashlib.sha1(repr((revisions, events)).encode('utf-8')).hexdigest()[:12], 16),
    }
    if live_metrics:
        result['current_turn_metrics'] = live_metrics
    return result


def _transcript_worktree_inputs(board):
    from tatai.web.handlers import worktree

    store = worktree.worktree_store(board)
    snapshot = _worktree_snapshot(board, store)
    records = None if snapshot is None else snapshot['worktrees']
    return store, snapshot, worktree.deployment_records(board, records=records)


def _snapshot_integrator_row(board, session_id, snapshot):
    if snapshot is None:
        from tatai.core.worktree_integrator import integrator_row
        return integrator_row(board, session_id)
    return next((row for row in snapshot['repo_integrators'] if row['session_id'] == session_id), None)


def _conflict_jobs(store, snapshot, record_id):
    if snapshot is None:
        return store.list_integration_jobs(worktree_session_id=record_id)
    return (job for job in snapshot['integration_jobs'] if job['worktree_session_id'] == record_id)


def _trigger_snapshot_stamp(board):
    data_dir = db.db_path(vars(board).get('data_dir')).parent
    return (turn_triggers.trigger_write_rev(), db.effective_worktree_db_signature(data_dir),
            wal_keeper.db_and_wal_signature(data_dir / 'schedules.sqlite3'))


def _full_snapshot_context(board, session_id, *, ledger_only, include_question_cards, integrator,
                           worktree_inputs, ancestors=frozenset()):
    """Describe every input to a settled timeline without loading any messages."""
    from tatai.core import team_orchestrator, teams
    from tatai.web.handlers import worktree

    if integrator is not None:
        batches = integrator['meta'].get('batches', [])
        if integrator['active_batch_id'] or any(batch.get('state') not in {'settled', 'blocked', 'dismissed', 'superseded', 'canceled', 'completed', 'failed'} for batch in batches):
            return None
    else:
        view = _session_task(board, session_id, single_model=True)
        if not ledger_only and view.get('status') not in {'completed', 'idle', 'paused', 'failed', 'stopped'}:
            return None

    trigger_stamp = _trigger_snapshot_stamp(board)
    store, snapshot, deployments = worktree_inputs
    records = store.list_worktrees() if snapshot is None else snapshot['worktrees']
    conflicts = worktree.conflict_records(board, records=records)
    bound, _ = worktree._bound_records(store, records=records)
    integrator_rows = store.list_repo_integrators() if snapshot is None else snapshot['repo_integrators']
    integrators = {row['session_id'] for row in integrator_rows}
    outbox_sessions = set()
    visited = set()

    def dependencies(sid, *, ledger_only):
        if sid in visited or sid in ancestors or sid in integrators:
            return None
        visited.add(sid)
        task = _session_task(board, sid)
        if task.get('status') in {'queued', 'running', 'starting'} or task.get('status_pending'):
            return None
        outbox_sessions.add(sid)
        raw_stamp = team_key = None
        if ledger_only or teams.has_team_history(sid):
            info, _, _, _, target, _, team_key = team_orchestrator._team_transcript_context(
                board, sid, ledger_only, include_question_cards,
            )
            if (team_key is None or ((info or {}).get('state') or {}).get('status') == 'running'
                    or team_orchestrator.is_team_run_active(sid)):
                return None
            # The team key includes the ledger stamp and any projected root or
            # coordinator transcript versions. A virtual root needs no native file.
            outbox_sessions.add(target)
        else:
            raw_stamp = raw_transcript_cache_stamp(board, task)
            if raw_stamp is None:
                return None

        conflict = bound.get(sid)
        conflict_jobs = ()
        if conflict and conflict['managed_by_tower'] and worktree._record_sid(conflict) == sid:
            if worktree.conflict_activity_signature(conflict)[0]:
                return None
            record_id = conflict['session_id']
            jobs = tuple(_conflict_jobs(store, snapshot, record_id))
            if any(job['state'] in {'resolving_conflict', 'conflict_returning'} or any(
                attempt.get('state') == 'running' for attempt in (job['meta'].get('conflict_requests') or {}).values()
            ) for job in jobs):
                return None
            conflict_jobs = tuple(job for job in jobs if job['conflict_attempts'] or job['meta'].get('conflict_requests'))

        deploy = ()
        if record := deployments.get(sid):
            children = worktree._record_children(board, record)
            handoff = record['meta'].get('deploy_handoff') or {}
            active = worktree._active_deploy_child(board, children)
            state = worktree._deploy_status(board, handoff, active)
            if active or state in {'queued', 'running'}:
                return None
            child_versions = []
            for entry in children:
                child_sid = entry['session_id']
                child_task = _session_task(board, child_sid)
                times = tuple(child_task.get(field) for field in ('completed_at', 'last_activity_at', 'updated_at'))
                child_key = ()
                if child_task or teams.has_team_history(child_sid):
                    child_key = dependencies(child_sid, ledger_only=not child_task)
                    if child_key is None:
                        return None
                child_versions.append((times, child_key))
            deploy = (state, tuple(child_versions))
        return raw_stamp, team_key, conflict_jobs, deploy

    if integrator is not None:
        visited.add(session_id)
        outbox_sessions.add(session_id)
        child_versions = []
        for batch in batches:
            child_sid = batch.get('run_session_id')
            if child_sid and child_sid not in visited:
                child_key = dependencies(child_sid, ledger_only=False)
                if child_key is None:
                    return None
                child_versions.append((child_sid, child_key))
        events = integrator['meta'].get('events', [])
        titles = _integrator_source_titles(board, batches, events)
        versions = (integrator['title'], integrator['active_run_session_id'], batches, events, titles,
                    tuple(child_versions))
        return (None, versions, trigger_stamp), outbox_sessions, visited

    versions = dependencies(session_id, ledger_only=ledger_only)
    if versions is None:
        return None
    stamp = (teams.ledger_stamp(session_id) if not view else
             content_stamp(board, view, include_outbox=False, deploy_records=deployments, conflict_records=conflicts))
    return (stamp, versions, trigger_stamp), outbox_sessions, visited


def read_transcript(board, session_id, *, ledger_only=False, include_question_cards=False,
                    copy_result=True, _visited=None, _image_sources=None, _cache_nested=False):
    """Read the complete timeline. Borrowed results must be treated as read-only."""
    from tatai.core import teams

    visited = set() if _visited is None else _visited
    if session_id in visited:
        return {'messages': [], 'revision': 0}
    worktree_inputs = _transcript_worktree_inputs(board)
    _, snapshot, deployments = worktree_inputs
    integrator = _snapshot_integrator_row(board, session_id, snapshot)
    context = None
    team_fallback = False
    cache_id = (session_id, ledger_only, include_question_cards)
    if (_visited is None or _cache_nested) and _image_sources is None:
        ancestors = frozenset(visited)
        context = _full_snapshot_context(
            board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
            integrator=integrator, worktree_inputs=worktree_inputs, ancestors=ancestors,
        )
        if context is not None:
            key, outbox_sessions, dependencies = context
            cached = get_transcript_snapshot(board, 'full', cache_id, key)
            team_fallback = (integrator is None and session_id not in deployments
                             and (ledger_only or teams.has_team_history(session_id)))
            if not any(followup_outbox.has_unlanded(sid) for sid in outbox_sessions):
                if cached is None and team_fallback:
                    cached = _cached_team_transcript(board, session_id, ledger_only, include_question_cards)
                    if cached and not _can_borrow_unprojected(board, session_id, cached['result'], trigger_stamp=key[-1]):
                        cached = None
                if cached is not None:
                    visited.update(dependencies)
                    if _visited is None:
                        persist_tail_snapshot(board, session_id, cached['result'], ledger_only=ledger_only,
                                              include_question_cards=include_question_cards, _context=context)
                    return deepcopy(cached['result']) if copy_result else cached['result']

    visited.add(session_id)
    if integrator is not None:
        result = _integrator_transcript(board, integrator, visited, include_question_cards, _image_sources)
    else:
        result = _read_projected_transcript(
            board, session_id, visited, _image_sources, ledger_only=ledger_only, deployments=deployments,
            include_question_cards=include_question_cards, copy_result=copy_result and context is None,
        )

    # A settled pure team timeline is already charged to the ledger prefix.
    # Object identity proves that the projection returned that very snapshot.
    if team_fallback:
        cached = _cached_team_transcript(board, session_id, ledger_only, include_question_cards)
        if cached and cached['result'] is result and _can_borrow_unprojected(
            board, session_id, result, triggers_projected=True,
        ):
            if _visited is None:
                persist_tail_snapshot(board, session_id, result, ledger_only=ledger_only,
                                      include_question_cards=include_question_cards, _context=context)
            return deepcopy(result) if copy_result else result

    if context is not None:
        # A final append, trigger write, or state change may race the cold read.
        current_inputs = _transcript_worktree_inputs(board)
        current_integrator = _snapshot_integrator_row(board, session_id, current_inputs[1])
        if (integrator is None) == (current_integrator is None):
            current = _full_snapshot_context(
                board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
                integrator=current_integrator, worktree_inputs=current_inputs, ancestors=ancestors,
            )
            if current == context:
                put_transcript_snapshot(board, 'full', cache_id, key, result, content_stamp=key[0])
                if _visited is None and _image_sources is None:
                    persist_tail_snapshot(board, session_id, result, ledger_only=ledger_only,
                                          include_question_cards=include_question_cards, _context=current)
    if copy_result and (context is not None or integrator is not None):
        return deepcopy(result)
    return result


def _read_projected_transcript(board, session_id, visited, image_sources, *, ledger_only,
                               include_question_cards, copy_result, deployments=None):
    from tatai.core import teams
    from tatai.web.handlers import worktree

    result = _read_session_transcript(
        board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
        copy_result=copy_result,
    )
    result = _with_worktree_conflict_messages(board, session_id, result)
    messages = result.get('messages') or []
    visible = []
    changed = False
    for message in messages:
        if _is_post_deploy_report_trigger(message):
            changed = True
            continue
        if _has_worktree_control_tag(message):
            text = message['text']
            cleaned = text
            while True:
                stripped = strip_trailing_worktree_deploy_handoff_tag(
                    strip_worktree_deploy_callback_cancel(strip_worktree_merge_handoff_tag(cleaned)))
                if stripped == cleaned:
                    break
                cleaned = stripped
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
    if deployments is None:
        _, _, deployments = _transcript_worktree_inputs(board)
    record = deployments.get(session_id)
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
                                include_question_cards=include_question_cards, copy_result=copy_result,
                                _visited=visited)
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
    messages = _timeline_messages(rows, session_id, image_sources)
    revision = int(hashlib.sha1(repr((revisions, events)).encode('utf-8')).hexdigest()[:12], 16)
    result = dict(result, messages=messages, revision=revision)
    parent_running = _session_task(board, session_id, single_model=True).get('status') == 'running'
    if state in {'queued', 'running'} and not parent_running:
        result.pop('current_turn_metrics', None)
        if live_metrics:
            result['current_turn_metrics'] = live_metrics
    return result



def _tail_snapshot_context(board, session_id, ledger_only, include_question_cards):
    inputs = _transcript_worktree_inputs(board)
    integrator = _snapshot_integrator_row(board, session_id, inputs[1])
    return _full_snapshot_context(board, session_id, ledger_only=ledger_only,
                                  include_question_cards=include_question_cards,
                                  integrator=integrator, worktree_inputs=inputs)


def _tail_cache_key(session_id, ledger_only, include_question_cards):
    return json.dumps([session_id, bool(ledger_only), bool(include_question_cards)], separators=(',', ':'))


def _tail_context_stamp(board, context):
    # Persist semantic inputs, not the process-local trigger counter or SQLite WAL
    # fingerprints: checkpoints and restarts must not invalidate unchanged windows.
    data_dir = vars(board).get('data_dir')
    triggers = {sid: turn_triggers.load_session_triggers(sid, data_dir=data_dir)
                for sid in sorted(context[1]) if sid}
    signature = (f'v{_TAIL_CONTRACT_VERSION}:' + repr(context[0][:-1])
                 + json.dumps(triggers, sort_keys=True, ensure_ascii=False))
    return hashlib.sha256(signature.encode()).hexdigest()


def persist_tail_snapshot(board, session_id, result, *, ledger_only=False, include_question_cards=False,
                          sync=False, _context=None):
    """Save the raw bounded view, never the TRAE presentation or pending outbox overlay."""
    try:
        context = _context or _tail_snapshot_context(board, session_id, ledger_only, include_question_cards)
        if context is None or any(followup_outbox.has_unlanded(sid) for sid in context[1]):
            return
        window = transcript_tail_window(result, 40)
        window['_tail_context_stamp'] = _tail_context_stamp(board, context)
        stamp = context[0][0]
        if stamp is None:
            from tatai.core import worktree_integrator
            inputs = _transcript_worktree_inputs(board)
            views = worktree_integrator.integrator_session_views(board, session_id=session_id, snapshot=inputs[1])
            if not views:
                return
            stamp = content_stamp(board, views[0], include_outbox=False)
        if stamp is None:
            return
        transcript_tail_store.put_tail_snapshot(board, _tail_cache_key(session_id, ledger_only, include_question_cards),
                                                session_id, stamp, window, sync=sync)
    except Exception:
        pass


def persisted_tail_snapshot(board, session_id, *, content_stamp=None, tail=40, ledger_only=False,
                            include_question_cards=False):
    """Validate an L2 window without parsing any native transcript or ledger."""
    try:
        if tail > 40:
            return None
        context = _tail_snapshot_context(board, session_id, ledger_only, include_question_cards)
        if context is None or any(followup_outbox.has_unlanded(sid) for sid in context[1]):
            return None
        stamp = context[0][0] if content_stamp is None else content_stamp
        if stamp is None:
            return None
        result = transcript_tail_store.get_tail_snapshot(
            board, _tail_cache_key(session_id, ledger_only, include_question_cards), stamp, tail)
        if result is None or result.pop('_tail_context_stamp', None) != _tail_context_stamp(board, context):
            return None
        # A smaller request retains the persisted turn-aligned window and its real coordinates.
        return result
    except Exception:
        return None


def cached_transcript_snapshot(board, session_id, *, has_history, ledger_only=False, include_question_cards=False):
    """Borrow a read-only snapshot without reading native logs or the team ledger."""
    worktree_inputs = _transcript_worktree_inputs(board)
    _, snapshot, deployments = worktree_inputs
    integrator = _snapshot_integrator_row(board, session_id, snapshot)
    context = _full_snapshot_context(
        board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
        integrator=integrator, worktree_inputs=worktree_inputs,
    )
    if context is not None:
        key, outbox_sessions, _ = context
        if any(followup_outbox.has_unlanded(sid) for sid in outbox_sessions):
            return None
        snapshot = get_transcript_snapshot(board, 'full', (session_id, ledger_only, include_question_cards), key)
        if snapshot is not None:
            return snapshot
    if integrator is not None or session_id in deployments:
        return None
    if has_history or ledger_only:
        snapshot = _cached_team_transcript(board, session_id, ledger_only, include_question_cards)
    else:
        snapshot = get_transcript_snapshot(board, 'host', session_id, _host_snapshot_stamp(board, session_id))
    return snapshot if snapshot and _can_borrow_unprojected(
        board, session_id, snapshot['result'], trigger_stamp=context[0][-1] if context is not None else None,
    ) else None


def _cached_team_transcript(board, session_id, ledger_only, include_question_cards):
    from tatai.core.team_orchestrator import cached_team_transcript

    return cached_team_transcript(
        board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
    )


def _can_borrow_unprojected(board, session_id, result, *, triggers_projected=False, trigger_stamp=None):
    messages = result['messages']
    if triggers_projected:
        return _scan_unprojected(board, session_id, result, triggers_projected=True)
    if trigger_stamp is None:
        trigger_stamp = _trigger_snapshot_stamp(board)
    key = (session_id, id(messages), len(messages), result.get('revision'), trigger_stamp)
    with _transcript_lock(board):
        cache = vars(board).setdefault('_unprojected_transcript_checks', {})
        if key in cache:
            return cache[key]
    allowed = _scan_unprojected(board, session_id, result)
    with _transcript_lock(board):
        cache[key] = allowed
        if len(cache) > 256:
            del cache[next(iter(cache))]
    return allowed


def _scan_unprojected(board, session_id, result, *, triggers_projected=False):
    messages = result['messages']
    if any(
        is_worktree_conflict_trigger(message) or _is_post_deploy_report_trigger(message)
        or _has_worktree_control_tag(message) or _has_hallucinated_turn_tail(message) for message in messages
    ):
        return False
    # Human follow-ups also have request IDs. Validate candidates against the
    # trigger stores unless projection has already returned this same object.
    return (triggers_projected or not turn_triggers.has_potential_system_trigger(messages)
            or with_system_trigger_messages(board, session_id, result) is result)


def warm_transcript_cache(board, session_id):
    view = _session_task(board, session_id, single_model=True)
    if view.get('status') != 'completed':
        return None
    stamp = content_stamp(board, view)
    native_stamp = _host_snapshot_stamp(board, session_id)
    result = read_transcript(board, session_id, include_question_cards=True, copy_result=False)
    # The first read can discover a transcript path, or race the final log append.
    view = _session_task(board, session_id, single_model=True)
    if view.get('status') == 'completed' and (
        content_stamp(board, view) != stamp or _host_snapshot_stamp(board, session_id) != native_stamp
    ):
        result = read_transcript(board, session_id, include_question_cards=True, copy_result=False)
    return result


def queue_transcript_prewarm(board, session_id) -> bool:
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
                return False
            pending.add(session_id)
        return True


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
    if session_id in _visited:
        return None
    _, snapshot, deployments = _transcript_worktree_inputs(board)
    if _snapshot_integrator_row(board, session_id, snapshot) or session_id in deployments:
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
        if isinstance(entry, dict) and entry.get('kind') == 'file':
            return read_saved_image(entry)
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
