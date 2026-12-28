"""Follow-ups the browser still shows as sending or failed (the cross-device outbox), reconciled with the transcript."""
from datetime import datetime
import math
from pathlib import Path
import re

import followup_outbox

from tatai.core.uploads import attachment_descriptor
from tatai.core.prompts import extract_referenced_sessions, public_referenced_sessions, strip_prompt_prefixes
from tatai.core.transcripts import read_transcript

_ISO_FRAC_RE = re.compile(r'\.(\d+)(?=(?:[+-]\d{2}:?\d{2})?$)')
_ISO_TZ_NO_COLON_RE = re.compile(r'([+-]\d{2})(\d{2})$')


def _parse_message_time_sec(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        if math.isfinite(num) and num > 0:
            return num / 1000.0 if num > 1e11 else num
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            num = float(raw)
        except ValueError:
            num = None
        if num is not None:
            if math.isfinite(num) and num > 0:
                return num / 1000.0 if num > 1e11 else num
            return None
        iso = raw[:-1] + '+00:00' if raw.endswith(('Z', 'z')) else raw
        iso = _ISO_TZ_NO_COLON_RE.sub(r'\1:\2', iso)
        iso = _ISO_FRAC_RE.sub(lambda m: '.' + m.group(1)[:6].ljust(6, '0'), iso)
        try:
            parsed = datetime.fromisoformat(iso).timestamp()
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) and parsed > 0 else None
    return None


def _baseline_count_at(messages, ts):
    msgs = messages or []
    if not msgs or not isinstance(ts, (int, float)) or isinstance(ts, bool) or not math.isfinite(ts) or ts < 1e9:
        return len(msgs)
    for idx, msg in enumerate(msgs):
        if not isinstance(msg, dict):
            continue
        msg_ts = _parse_message_time_sec(msg.get('timestamp'))
        if msg_ts is not None and msg_ts >= 1e9 and msg_ts > ts + 0.5:
            return idx
    return len(msgs)


def _synthetic_followup_id(session_id, state):
    req_id = state.get('client_request_id')
    if isinstance(req_id, str) and req_id:
        return req_id
    ts = int(float(state.get('submitted_at') or state.get('updated_at') or 0.0) * 1000)
    return f'mem_{session_id[:8]}_{ts}'


def has_unlanded(session_id):
    return followup_outbox.has_unlanded(session_id)


def list_unlanded_by_session():
    return followup_outbox.list_unlanded_by_session()


def _is_internal_team_followup(state, req_id):
    """True for orchestrator-internal worker/feedback dispatches that must never surface as user bubbles."""
    if state.get('internal_team_step') or state.get('suppress_outbox'):
        return True
    if isinstance(req_id, str) and req_id.startswith('team_') and not req_id.startswith('team_req_'):
        return True
    return False


def build_session_outbox(board, session_id, state_snap=None, *, messages=None, include_references=True):
    """Return reconciled cross-device unlanded outbox items for `session_id`."""
    has_db_unlanded = followup_outbox.has_unlanded(session_id)
    synth_candidate = None
    if (
        isinstance(state_snap, dict)
        and not state_snap.get('dismissed')
        and not state_snap.get('internal_team_step')
        and not state_snap.get('suppress_outbox')
        and state_snap.get('original_prompt')
        and state_snap.get('status') in {'waiting_session', 'waiting_relay', 'starting', 'running', 'failed', 'canceled'}
    ):
        req_id = _synthetic_followup_id(session_id, state_snap)
        if not _is_internal_team_followup(state_snap, req_id) and not followup_outbox.has_request(session_id, req_id):
            synth_candidate = (req_id, state_snap)
    if messages is None and (has_db_unlanded or synth_candidate is not None):
        messages = read_transcript(board, session_id).get('messages') or []
    items = followup_outbox.list_unlanded(session_id)
    if synth_candidate is not None:
        req_id, st = synth_candidate
        if not any(item.get('requestId') == req_id for item in items):
            mapped = followup_outbox.map_followup_status(
                st.get('status'),
                stopped=bool(st.get('stopped')),
                error=st.get('error'),
            )
            if mapped is not None:
                m_state, m_stopped, m_error = mapped
                text = strip_prompt_prefixes(st.get('original_prompt') or '')
                raw_paths = st.get('image_paths') or []
                image_ids = [Path(p).name for p in raw_paths if isinstance(p, str) and p]
                exact = any(
                    isinstance(m, dict) and (m.get('role') == 'user' or m.get('kind') == 'system_trigger')
                    and m.get('request_id') == req_id
                    for m in (messages or [])
                )
                already_landed = exact or (
                    m_state != 'failed'
                    and followup_outbox.count_matches(messages or [], text, image_ids) > 0
                )
                if not already_landed:
                    ts = float(st.get('submitted_at') or st.get('updated_at') or 0.0)
                    upd = float(st.get('updated_at') or ts)
                    items.append({
                        'requestId': req_id,
                        'text': text,
                        'imageIds': image_ids,
                        'images': [
                            attachment_descriptor(session_id, iid, i + 1)
                            for i, iid in enumerate(image_ids)
                        ],
                        'quote': st.get('quote') if isinstance(st.get('quote'), dict) else None,
                        'referenced_sessions': (
                            public_referenced_sessions(st.get('referenced_sessions'))
                            or extract_referenced_sessions(st.get('original_prompt'))
                        ),
                        'model': st.get('model') or '',
                        'effort': st.get('effort') or '',
                        'state': m_state,
                        'stopped': m_stopped,
                        'error': m_error or '',
                        'baselineCount': _baseline_count_at(messages, ts),
                        'baselineMatches': 0,
                        'createdAt': ts,
                        'updatedAt': upd,
                    })
                    items.sort(key=lambda x: x.get('createdAt') or 0.0)
    if not include_references:
        for item in items:
            item['referenced_sessions'] = []
    return items
