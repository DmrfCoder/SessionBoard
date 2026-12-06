"""A session's transcript as the browser sees it, whichever host it belongs to.

Dispatches to the host readers in tatai.hosts.*.transcript; until the host
adapter interface exists (M1-4) this module imports them directly.
"""
import base64
import binascii
import json
from pathlib import Path
import re

import antigravity_sessions
import claude_sessions
import followup_outbox
from inline_images import read_saved_image
import session_hosts

from tatai.core.transcript_cache import _transcript_lock
from tatai.hosts.antigravity.transcript import read_antigravity_transcript
from tatai.hosts.claude.transcript import read_claude_transcript
from tatai.hosts.codex.transcript import _read_codex_transcript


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
    last user message the browser already has. `start` tells it where to splice,
    and `prefix_sig` verifies `messages[:start]` has not shifted (e.g. from an
    earlier CLI continuation splice).
    """
    messages = data.get('messages') or []
    try:
        since = int(since)
    except (TypeError, ValueError):
        return data
    if since <= 0 or since > len(messages):
        return data
    start = 0
    for index in range(since - 1, -1, -1):
        if messages[index].get('role') == 'user':
            start = index
            break
    return dict(
        data,
        messages=messages[start:],
        start=start,
        total=len(messages),
        prefix_sig=transcript_prefix_sig(messages[:start]),
    )


def read_raw_host_transcript(board, session_id):
    """Read the underlying host transcript directly, bypassing multi-agent team ledger wrapping.

    Essential when an existing single-agent session is upgraded in-place into a team session
    and bound as a worker (`worker_session_id == root_session_id`).
    """
    provider = session_hosts.owner(session_id)['provider']
    if provider == 'trae':
        from tatai.core.turn_metrics import attach_turn_metrics
        result = session_hosts.transcript(session_id)
        with board.lock:
            task = dict(board.sessions.get(session_id) or {})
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
    if followup_outbox.has_unlanded(session_id):
        followup_outbox.reconcile(session_id, result.get('messages') or [])
    return result


def read_transcript(board, session_id, *, ledger_only=False, include_question_cards=False):
    from tatai.core import teams
    if ledger_only or teams.has_team_history(session_id):
        from tatai.core import team_orchestrator
        return team_orchestrator.read_team_transcript(
            board, session_id, ledger_only=ledger_only, include_question_cards=include_question_cards,
        )
    return read_raw_host_transcript(board, session_id)


def read_transcript_image(board, session_id, message_index, image_index, *, include_question_cards=False):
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
        read_raw_host_transcript(board, session_id)
    else:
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
