"""The board's per-session follow-up state: replacing it in place, the CLI follow-ups queued until
a session is idle, and whether a follow-up runs through a CLI or ACP runner."""
from pathlib import Path
import time

import antigravity_followups as antigravity_queue
import cli_turn_runner
import followup_outbox

from tatai import paths
from tatai.core import teams
from tatai.core.prompts import (
    image_prompt,
    normalize_output_carrier,
    quoted_followup,
    should_append_board_guidance,
    with_reply_language,
    with_reply_style,
    with_visual_guidance,
)
from tatai.core.uploads import uploaded_image_path
from tatai.hosts.antigravity import acp as agy_acp
from tatai.hosts.antigravity.state import effective_antigravity_transport
from tatai.storage import stores as storage


MAX_QUEUED_FOLLOWUPS = 20
QUEUED_FOLLOWUPS_KV_KEY = 'queued_cli_followups_v1'
ORPHAN_OUTBOX_HEAL_MAX_AGE_S = 6 * 3600


def pending_cli_followups(board):
    pending = getattr(board, 'pending_cli_followups', None)
    if pending is None:
        pending = board.pending_cli_followups = {}
    return pending


def _normalize_queue_entry(entry):
    if isinstance(entry, list):
        return [item for item in entry if isinstance(item, dict)]
    if isinstance(entry, dict):
        return [entry]
    return []


def _serialize_queued_spec(spec):
    if not isinstance(spec, dict):
        return None
    out = {}
    for k, v in spec.items():
        if k == 'image_paths':
            out[k] = [str(p) for p in (v or []) if isinstance(p, (str, Path)) and str(p).strip()]
        elif isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, (dict, list)):
            out[k] = v
    return out if out.get('request_id') else None


def _deserialize_queued_spec(spec):
    if not isinstance(spec, dict):
        return None
    out = dict(spec)
    raw_images = out.get('image_paths')
    if isinstance(raw_images, list):
        out['image_paths'] = [Path(p) for p in raw_images if isinstance(p, (str, Path)) and str(p).strip()]
    else:
        out['image_paths'] = []
    return out if out.get('request_id') else None


def persist_queued_cli_followups(board):
    """Persist the per-session queued follow-up map into `runtime_kv` so restarts never drop queues."""
    if not getattr(board, '_persist_queued', True):
        return
    try:
        pending = pending_cli_followups(board)
        payload = {}
        for sid, entry in pending.items():
            if not isinstance(sid, str) or not sid:
                continue
            items = [s for s in (_serialize_queued_spec(x) for x in _normalize_queue_entry(entry)) if s is not None]
            if items:
                payload[sid] = items[:MAX_QUEUED_FOLLOWUPS]
        if payload:
            storage.set_kv(paths.DATA_DIR, QUEUED_FOLLOWUPS_KV_KEY, payload)
        else:
            storage.delete_kv(paths.DATA_DIR, QUEUED_FOLLOWUPS_KV_KEY)
    except Exception:
        pass


def _rebuild_spec_from_outbox(board, sid, row):
    req_id = row.get('requestId')
    if not isinstance(req_id, str) or not req_id:
        return None
    task = (getattr(board, 'sessions', None) or {}).get(sid) or {}
    provider = row.get('provider') or task.get('provider') or 'codex'
    if provider == 'trae':
        return None
    clean_prompt = str(row.get('text') or '').strip()
    img_ids = [item for item in (row.get('imageIds') or []) if isinstance(item, str) and item.strip()]
    image_paths = []
    for img_id in img_ids:
        try:
            p = Path(uploaded_image_path(sid, img_id))
            if p.is_file():
                image_paths.append(p)
        except Exception:
            continue
    if not clean_prompt and not image_paths:
        return None
    output_carrier = normalize_output_carrier(row.get('output_carrier'))
    quote = row.get('quote') if isinstance(row.get('quote'), dict) else None
    image_tool = 'Read' if provider == 'claude' else ('read_file' if provider == 'antigravity' else None)
    if image_tool:
        raw_prompt = with_reply_language(quoted_followup(image_prompt(clean_prompt, image_paths, tool=image_tool), quote))
    else:
        raw_prompt = with_reply_language(quoted_followup(image_prompt(clean_prompt, image_paths), quote))
    if provider != 'team' and should_append_board_guidance(output_carrier):
        raw_prompt = with_visual_guidance(
            raw_prompt, host=provider, model=row.get('model') or task.get('model'), output_carrier=output_carrier,
        )
        if not (task.get('is_team_worker') or teams.root_for_worker_session(sid)):
            raw_prompt = with_reply_style(raw_prompt, output_carrier=output_carrier)
    spec = {
        'provider': provider,
        'request_id': req_id,
        'prompt': raw_prompt,
        'raw_prompt': raw_prompt,
        'clean_prompt': clean_prompt,
        'quote': quote,
        'model': row.get('model') or None,
        'effort': row.get('effort') or None,
        'output_carrier': output_carrier,
        'stage': None,
        'image_paths': image_paths,
        'created_at': float(row.get('createdAt') or time.time()),
        'provenance_verified': False, 'input_kind': 'external_api',
        'intent_source': 'recovered_outbox', 'input_origin': 'recovered_outbox',
    }
    if row.get('workflow_read_only'):
        spec['workflow_read_only'] = True
    if provider == 'antigravity':
        agy_hint = (getattr(board, 'antigravity_transcripts', None) or {}).get(sid)
        if effective_antigravity_transport(task, transcript_hint=agy_hint) == 'app':
            spec['transport'] = 'app_sidecar'
            spec['prompt'] = antigravity_queue.delivery_text(raw_prompt, req_id)
            spec['model'] = None
            spec['effort'] = None
    return spec


def restore_queued_cli_followups(board):
    """Hydrate persisted queued follow-ups on startup and self-heal any recent orphan `queued` outbox rows."""
    restored = {}
    now = time.time()
    try:
        saved = storage.get_kv(paths.DATA_DIR, QUEUED_FOLLOWUPS_KV_KEY, default={})
    except Exception:
        saved = {}
    try:
        unlanded_by_sid = followup_outbox.list_unlanded_by_session(for_recovery=True)
    except Exception:
        unlanded_by_sid = {}

    known_sessions = getattr(board, 'sessions', None) or {}
    changed = False

    if isinstance(saved, dict):
        for sid, entry in saved.items():
            if not isinstance(sid, str) or sid not in known_sessions:
                changed = True
                continue
            outbox_rows = unlanded_by_sid.get(sid) or []
            outbox_by_id = {r.get('requestId'): r for r in outbox_rows if isinstance(r, dict) and r.get('requestId')}
            kept = []
            for raw_spec in _normalize_queue_entry(entry):
                spec = _deserialize_queued_spec(raw_spec)
                if spec is None:
                    changed = True
                    continue
                rid = spec.get('request_id')
                ob = outbox_by_id.get(rid)
                # If outbox explicitly tracks this request in a non-queued state, skip stale entry.
                if ob is not None and ob.get('state') != 'queued':
                    changed = True
                    continue
                kept.append(spec)
            if kept:
                restored[sid] = kept[:MAX_QUEUED_FOLLOWUPS]
            else:
                changed = True

    # Self-heal recent (or active-session) unlanded `queued` rows in board_outbox
    # that were stranded before queue persistence existed, while avoiding resurrecting
    # ancient zombie rows on already-completed sessions from days ago.
    for sid, rows in (unlanded_by_sid or {}).items():
        if sid not in known_sessions or not isinstance(rows, list):
            continue
        task_status = (known_sessions.get(sid) or {}).get('status')
        existing_ids = {item.get('request_id') for item in restored.get(sid, [])}
        for row in rows:
            if not isinstance(row, dict) or row.get('state') != 'queued':
                continue
            rid = row.get('requestId')
            if not rid or rid in existing_ids:
                continue
            created_at = row.get('createdAt')
            is_recent = isinstance(created_at, (int, float)) and (now - float(created_at)) <= ORPHAN_OUTBOX_HEAL_MAX_AGE_S
            if task_status != 'running' and not is_recent:
                continue
            try:
                spec = _rebuild_spec_from_outbox(board, sid, row)
            except Exception:
                continue
            if spec is not None:
                bucket = restored.setdefault(sid, [])
                if len(bucket) < MAX_QUEUED_FOLLOWUPS:
                    bucket.append(spec)
                    existing_ids.add(rid)
                    changed = True

    board.pending_cli_followups = restored
    if changed:
        persist_queued_cli_followups(board)
    return restored


def queued_followups_list(board, session_id):
    """Return the FIFO list of queued follow-up specs for `session_id` (caller holds `board.lock`)."""
    return list(_normalize_queue_entry(pending_cli_followups(board).get(session_id)))


def session_busy(board, sid):
    """Check admission under board.lock with both host and team activity."""
    from tatai.core import team_orchestrator
    task = board.sessions.get(sid) or {}
    followup = board.followups.get(sid) or {}
    return (
        task.get('status') == 'running'
        or bool(task.get('needs_input') or task.get('desktop_awaiting_question'))
        or followup.get('status') in {
            'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval',
        }
        or bool(followup.get('confirmation_pending'))
        or has_queued_followups(board, sid)
        or team_orchestrator.is_team_run_active(sid)
    )


def single_model_task_view(board, task, *, single_targets=None):
    """Expose the coordinator's live state under the visible session ID."""
    from tatai.core import teams
    sid = task['session_id']
    target_sid = (
        teams.resolve_single_model_target(sid) if single_targets is None else single_targets.get(sid)
    ) or sid
    result = dict(task)
    target = board.sessions.get(target_sid) if target_sid != sid else None
    if target:
        for key in (
            'provider', 'native_session_id', 'origin', 'endpoint', 'sub_origin',
            'status', 'status_pending', 'app_unread', 'last_error', 'needs_input',
            'desktop_awaiting_question', 'turn_started_at', 'prompt_at', 'last_event',
            'subagent_activity_at', 'active_subagents', 'current_turn_usage',
            'current_turn_tokens', 'context_tokens', 'context_limit',
            'compaction_count', 'last_compaction_at', 'last_turn_duration_ms',
        ):
            result.pop(key, None)
            if key in target:
                result[key] = target[key]
        for key in ('updated_at', 'last_activity_at'):
            result[key] = max(task.get(key) or 0, target.get(key) or 0)
    return target_sid, result


def has_queued_followups(board, session_id):
    return bool(_normalize_queue_entry(pending_cli_followups(board).get(session_id)))


def enqueue_cli_followup(board, session_id, spec):
    """Append `spec` to the per-session FIFO queue (caller holds `board.lock`)."""
    pending = pending_cli_followups(board)
    items = _normalize_queue_entry(pending.get(session_id))
    items.append(spec)
    pending[session_id] = items
    persist_queued_cli_followups(board)
    return list(items)


def pop_next_cli_followup(board, session_id, request_id=None):
    """Pop the head (or `request_id`-matching) queued spec; removes empty key (caller holds `board.lock`)."""
    pending = pending_cli_followups(board)
    items = _normalize_queue_entry(pending.get(session_id))
    if not items:
        if session_id in pending:
            pending.pop(session_id, None)
            persist_queued_cli_followups(board)
        return None, []
    idx = 0
    if request_id is not None:
        idx = next((i for i, item in enumerate(items) if item.get('request_id') == request_id), -1)
        if idx < 0:
            return None, list(items)
    popped = items.pop(idx)
    if items:
        pending[session_id] = items
    else:
        pending.pop(session_id, None)
    persist_queued_cli_followups(board)
    return popped, list(items)


def remove_queued_cli_followup(board, session_id, request_id=None):
    """Remove a queued spec by `request_id` (or head if None) (caller holds `board.lock`)."""
    return pop_next_cli_followup(board, session_id, request_id=request_id)


def update_queued_cli_followup(board, session_id, request_id, updater):
    """Mutate a queued spec matching `request_id` in place via `updater(spec)` (caller holds `board.lock`)."""
    pending = pending_cli_followups(board)
    items = _normalize_queue_entry(pending.get(session_id))
    for item in items:
        if item.get('request_id') == request_id:
            updater(item)
            pending[session_id] = items
            persist_queued_cli_followups(board)
            return item
    return None


def promote_queued_cli_followup(board, session_id, request_id):
    """Move the queued spec matching `request_id` to index 0 (caller holds `board.lock`)."""
    pending = pending_cli_followups(board)
    items = _normalize_queue_entry(pending.get(session_id))
    idx = next((i for i, item in enumerate(items) if item.get('request_id') == request_id), -1)
    if idx < 0:
        return None
    target = items.pop(idx)
    items.insert(0, target)
    pending[session_id] = items
    persist_queued_cli_followups(board)
    return target


def _is_cli_runner(obj):
    if obj is None:
        return False
    acp_cls = agy_acp.AcpTurnRunner
    if isinstance(acp_cls, type) and isinstance(obj, acp_cls):
        return True
    cls = cli_turn_runner.CliTurnRunner
    return isinstance(obj, cls) if isinstance(cls, type) else callable(getattr(obj, 'interrupt', None))


def _set_followup_state(board, session_id, new_state):
    existing = board.followups.get(session_id)
    if isinstance(existing, dict):
        if existing.get('workflow_read_only') and existing.get('client_request_id') == new_state.get('client_request_id'):
            new_state['workflow_read_only'] = True
        existing.clear()
        existing.update(new_state)
    else:
        board.followups[session_id] = new_state


def _clear_settled_followup(board, session_id):
    """Clear a previously settled followup record once a newer native turn or interaction supersedes it.

    Caller must hold `board.lock`.
    """
    followups = getattr(board, 'followups', None)
    if not isinstance(followups, dict):
        return False
    state = followups.get(session_id)
    if (isinstance(state, dict)
            and state.get('status') in {'completed', 'failed', 'canceled'}
            and not state.get('confirmation_pending')):
        followups.pop(session_id, None)
        return True
    return False
