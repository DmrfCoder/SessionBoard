"""Follow-ups the browser still shows as sending or failed (the cross-device outbox), reconciled with the transcript."""
from pathlib import Path

import followup_outbox

from tatai.core.transcripts import read_transcript


def _synthetic_followup_id(session_id, state):
    req_id = state.get('client_request_id')
    if isinstance(req_id, str) and req_id:
        return req_id
    ts = int(float(state.get('submitted_at') or state.get('updated_at') or 0.0) * 1000)
    return f'mem_{session_id[:8]}_{ts}'


def build_session_outbox(board, session_id, state_snap=None):
    """Return reconciled cross-device unlanded outbox items for `session_id`."""
    has_db_unlanded = followup_outbox.has_unlanded(session_id)
    synth_candidate = None
    if (
        isinstance(state_snap, dict)
        and not state_snap.get('dismissed')
        and state_snap.get('original_prompt')
        and state_snap.get('status') in {'waiting_session', 'waiting_relay', 'starting', 'running', 'failed', 'canceled'}
    ):
        req_id = _synthetic_followup_id(session_id, state_snap)
        if not followup_outbox.has_request(session_id, req_id):
            synth_candidate = (req_id, state_snap)
    messages = None
    if has_db_unlanded or synth_candidate is not None:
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
                text = st.get('original_prompt') or ''
                raw_paths = st.get('image_paths') or []
                image_ids = [Path(p).name for p in raw_paths if isinstance(p, str) and p]
                exact = any(
                    isinstance(m, dict) and m.get('role') == 'user' and m.get('request_id') == req_id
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
                            {'url': f'/api/sessions/{session_id}/uploads/{iid}', 'alt': f'图片 {i + 1}'}
                            for i, iid in enumerate(image_ids)
                        ],
                        'quote': st.get('quote') if isinstance(st.get('quote'), dict) else None,
                        'model': st.get('model') or '',
                        'effort': st.get('effort') or '',
                        'state': m_state,
                        'stopped': m_stopped,
                        'error': m_error or '',
                        'baselineCount': len(messages or []),
                        'baselineMatches': 0,
                        'createdAt': ts,
                        'updatedAt': upd,
                    })
                    items.sort(key=lambda x: x.get('createdAt') or 0.0)
    return items
