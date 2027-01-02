"""In-memory, fail-closed session binding and one-time call tickets for desktop MCP control."""
from __future__ import annotations

import secrets
import threading
import time

COORDINATOR_ACTIONS = frozenset({
    'dispatch_tasks',
    'wait_or_confirm',
    'cancel_or_replan',
    'publish_spec',
    'update_blackboard',
    'read_context',
})
WORKER_ACTIONS = frozenset({
    'submit_result',
    'read_context',
})
ALL_ACTIONS = COORDINATOR_ACTIONS | WORKER_ACTIONS

_DENY_INACTIVE = '仅限多 Agent 编排活跃会话使用'
_DENY_UNKNOWN_ACTION = '未知或非法的编排动作'
_DENY_ROLE_FORBIDDEN = '当前角色无权执行该编排动作'

_LOCK = threading.RLock()
_ACTIVE_CONVS: dict[str, dict] = {}
_TOKEN_CONVS: dict[str, set[str]] = {}
_CALL_TICKETS: dict[str, dict] = {}
_DESKTOP_USED_TOKENS: set[str] = set()


def _normalize_action(action) -> str:
    if not isinstance(action, str):
        return ''
    text = action.strip()
    if text.startswith('tower_'):
        text = text[6:]
    return text


def _normalize_ids(conversation_ids) -> list[str]:
    if isinstance(conversation_ids, str):
        raw = [conversation_ids]
    elif conversation_ids is None:
        raw = []
    else:
        raw = list(conversation_ids)
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cid = item.strip()
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def _prune_locked(now: float) -> None:
    expired_convs = [cid for cid, entry in _ACTIVE_CONVS.items() if entry['expires_at'] <= now]
    for cid in expired_convs:
        entry = _ACTIVE_CONVS.pop(cid, None)
        if entry is not None:
            cids = _TOKEN_CONVS.get(entry['step_token'])
            if cids is not None:
                cids.discard(cid)
                if not cids:
                    _TOKEN_CONVS.pop(entry['step_token'], None)
    expired_tickets = [tid for tid, entry in _CALL_TICKETS.items() if entry['expires_at'] <= now]
    for tid in expired_tickets:
        _CALL_TICKETS.pop(tid, None)


def register_active_conversation(
    conversation_ids,
    step_token: str,
    *,
    is_coordinator: bool,
    allow_submit_result: bool = False,
    role_id: str = '',
    run_id: str = '',
    ttl_seconds: float = 14400,
) -> list[str]:
    """Bind one or more active conversation IDs to a live step token."""
    token = step_token.strip() if isinstance(step_token, str) else ''
    ids = _normalize_ids(conversation_ids)
    if not token or not ids:
        return []
    now = time.monotonic()
    ttl = max(1.0, float(ttl_seconds))
    expires_at = now + ttl
    with _LOCK:
        _prune_locked(now)
        token_set = _TOKEN_CONVS.setdefault(token, set())
        for cid in ids:
            prev = _ACTIVE_CONVS.get(cid)
            if prev is not None and prev['step_token'] != token:
                old_set = _TOKEN_CONVS.get(prev['step_token'])
                if old_set is not None:
                    old_set.discard(cid)
                    if not old_set:
                        _TOKEN_CONVS.pop(prev['step_token'], None)
            _ACTIVE_CONVS[cid] = {
                'step_token': token,
                'is_coordinator': bool(is_coordinator),
                'allow_submit_result': bool(allow_submit_result),
                'role_id': str(role_id or ''),
                'run_id': str(run_id or ''),
                'expires_at': expires_at,
            }
            token_set.add(cid)
    return ids


def unregister_step_token(step_token: str) -> None:
    """Immediately revoke all conversation bindings and unconsumed tickets for a step token."""
    token = step_token.strip() if isinstance(step_token, str) else ''
    if not token:
        return
    with _LOCK:
        cids = _TOKEN_CONVS.pop(token, set())
        for cid in cids:
            entry = _ACTIVE_CONVS.get(cid)
            if entry is not None and entry['step_token'] == token:
                _ACTIVE_CONVS.pop(cid, None)
        stale_tickets = [tid for tid, entry in _CALL_TICKETS.items() if entry['step_token'] == token]
        for tid in stale_tickets:
            _CALL_TICKETS.pop(tid, None)
        _DESKTOP_USED_TOKENS.discard(token)


def used_desktop_mcp(step_token: str) -> bool:
    """Return whether a valid desktop MCP call ticket was consumed for this step token."""
    token = step_token.strip() if isinstance(step_token, str) else ''
    if not token:
        return False
    with _LOCK:
        return token in _DESKTOP_USED_TOKENS


def mint_call_ticket(
    conversation_id,
    *,
    action: str = '',
    ttl_seconds: float = 30.0,
) -> tuple[bool, str | None, str]:
    """Validate active session & role permissions and mint a one-time call ticket."""
    cid = conversation_id.strip() if isinstance(conversation_id, str) else ''
    now = time.monotonic()
    with _LOCK:
        _prune_locked(now)
        if not cid:
            return False, None, _DENY_INACTIVE
        entry = _ACTIVE_CONVS.get(cid)
        if entry is None:
            return False, None, _DENY_INACTIVE
        act = _normalize_action(action)
        if act not in ALL_ACTIONS:
            return False, None, _DENY_UNKNOWN_ACTION
        allowed_actions = COORDINATOR_ACTIONS if entry['is_coordinator'] else WORKER_ACTIONS
        if entry['is_coordinator'] and entry.get('allow_submit_result'):
            allowed_actions = (allowed_actions | {'submit_result'}) - {'publish_spec'}
        if act not in allowed_actions:
            return False, None, _DENY_ROLE_FORBIDDEN
        ticket = secrets.token_urlsafe(24)
        ttl = max(0.05, float(ttl_seconds))
        _CALL_TICKETS[ticket] = {
            'step_token': entry['step_token'],
            'action': act,
            'conversation_id': cid,
            'expires_at': now + ttl,
        }
        return True, ticket, ''


def consume_call_ticket(ticket, *, expected_action: str = '') -> str | None:
    """Atomically pop and validate a one-time call ticket, returning the step token or None."""
    raw = ticket.strip() if isinstance(ticket, str) else ''
    if not raw:
        return None
    now = time.monotonic()
    expected = _normalize_action(expected_action)
    with _LOCK:
        entry = _CALL_TICKETS.pop(raw, None)
        _prune_locked(now)
        if entry is None or entry['expires_at'] <= now:
            return None
        if expected and entry['action'] != expected:
            return None
        token = entry['step_token']
        _DESKTOP_USED_TOKENS.add(token)
        return token


def reset_for_tests() -> None:
    """Clear all in-memory bindings and tickets (test isolation helper)."""
    with _LOCK:
        _ACTIVE_CONVS.clear()
        _TOKEN_CONVS.clear()
        _CALL_TICKETS.clear()
        _DESKTOP_USED_TOKENS.clear()
