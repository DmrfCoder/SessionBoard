"""Search the message bodies of sessions visible in the board."""
from collections import Counter, OrderedDict
import math
from pathlib import Path
from queue import Empty, Queue
import re
import sqlite3
from threading import BoundedSemaphore, Lock, RLock, Thread
import time
from types import SimpleNamespace
from typing import NamedTuple

import antigravity_sessions
import claude_sessions
import cli_continuations
import observed_sessions
import session_hosts

from tatai.core import teams, turn_triggers, worktree_guard
from tatai.core.board import board_archived
from tatai.core.followup_state import single_model_task_view
from tatai.core.prompts import clean_automatic_title, strip_prompt_prefixes
from tatai.core.turn_metrics import parse_timestamp_seconds
from tatai.hosts.codex.transcript import _find_codex_rollout
from tatai.hosts.registry import get_adapter

SEARCH_BUDGET_SECONDS = 2.5
_CACHE_SESSIONS = 512
_CACHE_TEXT_BUDGET = 16 * 1024 * 1024
_ROLES = {'user', 'assistant'}
_LEDGER_ROLES = {'user': 'user', 'role_reply': 'assistant', 'system_trigger': 'event'}
_WORKTREE_TAGS = {
    worktree_guard.WORKTREE_CONTEXT_MARKER[1:-1],
    worktree_guard.WORKTREE_STATUS_MARKER[1:-1],
    worktree_guard.DEPLOY_HANDOFF_TAG,
    worktree_guard.MERGE_HANDOFF_TAG,
}
_PROTOCOL_TAG = re.compile(
    r'<(/?)(tower-[a-z][a-z0-9-]*|session-board-[a-z][a-z0-9-]*|board-reply-language|SYSTEM_MESSAGE)'
    r'(?=\s|/?>)(?:[^<>"\']|"[^"]*"|\'[^\']*\')*>',
    re.IGNORECASE,
)


def is_visible_session(board, task, continuation_ids, hidden_workers, hidden_deploys=None):
    if hidden_deploys is None:
        from tatai.web.handlers.worktree import hidden_deploy_session_ids
        hidden_deploys = hidden_deploy_session_ids(board)
    sid = task['session_id']
    return (
        sid not in continuation_ids
        and sid not in hidden_workers
        and sid not in hidden_deploys
        and task.get('launch_id') not in hidden_deploys
        and not task.get('worktree_deploy_source')
        and not task.get('is_team_worker')
        and not observed_sessions.is_ignored_background_session(task)
        and (task.get('observed_by_board') or task.get('created_by_board')
             or task.get('provider') == 'trae' or sid in board.rollout_paths)
    )


def _visible_sessions(board, include_archived):
    from tatai.core.worktree_integrator import integrator_session_views
    from tatai.web.handlers.worktree import hidden_deploy_session_ids

    continuation_ids = cli_continuations.all_child_ids()
    hidden_workers = teams.all_hidden_worker_session_ids()
    with board.lock:
        hidden_deploys = hidden_deploy_session_ids(board)
        snapshot = SimpleNamespace(sessions={sid: dict(task) for sid, task in board.sessions.items()})
        candidates = [task for task in snapshot.sessions.values()
                      if is_visible_session(board, task, continuation_ids, hidden_workers, hidden_deploys)]
        candidates.extend(integrator_session_views(board))
        archives = dict(board.archived_sessions)
    visible = []
    for task in candidates:
        # The same coordinator projection used by the session list determines
        # activity and archive status after a team switches back to single-model mode.
        _, view = single_model_task_view(snapshot, task)
        if include_archived or not board_archived(view, archives.get(task['session_id'])):
            visible.append((view.get('last_activity_at') or view.get('updated_at') or 0, task['session_id'], task))
    visible.sort(reverse=True)
    return [task for _, _, task in visible]


def _without_protocol(text, *, preserve_worktree_quotes=False):
    parts = []
    opened = []
    start = 0
    for tag in _PROTOCOL_TAG.finditer(text):
        closing, name = tag[1], tag[2].lower()
        if preserve_worktree_quotes and name in _WORKTREE_TAGS:
            continue
        if not opened:
            parts.append(text[start:tag.start()])
        if closing:
            if name in opened:
                del opened[len(opened) - 1 - opened[::-1].index(name):]
        elif not tag[0].endswith('/>'):
            opened.append(name)
        start = tag.end()
    if not opened:
        parts.append(text[start:])
    return ' '.join(' '.join(parts).split())


class _Message(NamedTuple):
    role: str
    text: str
    folded: str
    timestamp: object
    epoch: float


def _index_message(message, *, raw_prompt=False):
    role = message.get('role')
    text = message.get('text')
    system_trigger = message.get('kind') == 'system_trigger' or message.get('entry_kind') == 'system_trigger'
    if system_trigger:
        role = 'event'
        trigger = message.get('trigger') or {}
        text = ' '.join(value for value in (trigger.get('summary'), trigger.get('user_note')) if isinstance(value, str))
    public_event = system_trigger or (
        role == 'event' and message.get('kind') in {'worktree_deploy_event', 'worktree_integration_event'}
    )
    if ((role not in _ROLES and not public_event) or not isinstance(text, str) or message.get('tool_only')
            or message.get('kind') in {'compaction', 'system', 'tool', 'tool_call', 'tool_result'}):
        return None
    if role == 'user':
        if turn_triggers.is_legacy_system_trigger_text(text):
            return None
        user_text = teams.sanitize_team_user_message(text)
        if user_text is None:
            return None
        if raw_prompt or worktree_guard.WORKTREE_STATUS_MARKER in user_text:
            text = strip_prompt_prefixes(user_text)
    clean = _without_protocol(text, preserve_worktree_quotes=role == 'user')
    if not clean:
        return None
    stamp = message.get('timestamp')
    try:
        epoch = parse_timestamp_seconds(stamp)
    except (OSError, OverflowError):
        epoch = None
    if epoch is None or not math.isfinite(epoch):
        stamp, epoch = None, 0
    return _Message(role, clean, clean.casefold(), stamp, epoch)


def _file_stamp(path):
    if path is None:
        return None
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return (str(path), stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)


def _native_reader(board, sid, task):
    """Give the host reader request-local state so its parsing cache cannot block the board."""
    provider = task.get('provider') or 'codex'
    native_id = task.get('native_session_id') or sid
    reader = SimpleNamespace(lock=RLock(), sessions={sid: dict(task, native_session_id=native_id)}, transcripts={},
                             rollout_paths={}, claude_transcripts={}, antigravity_transcripts={})
    if provider == 'trae':
        files = [session_hosts.DB, Path(f'{session_hosts.DB}-wal')]
        return reader, (provider, tuple(map(_file_stamp, files)))

    continuation = cli_continuations.get(sid) or {}
    identities = [(sid, native_id)]
    for segment in continuation.get('cli_chain', []):
        cli_id = segment.get('cli_id')
        if cli_id:
            identities.append((segment.get('child_session_id') or session_hosts.canonical(provider, cli_id), cli_id))
    stamps = []
    for index, (board_id, native) in enumerate(identities):
        if provider == 'codex':
            rollout_id = native if index else sid
            hint = board.rollout_paths.get(rollout_id)
            if hint is not None and Path(hint).is_file():
                reader.rollout_paths[rollout_id] = Path(hint)
            path = _find_codex_rollout(reader, rollout_id)
        elif provider == 'claude':
            path = claude_sessions.find_transcript(native, board.claude_transcripts.get(board_id))
            if path is not None:
                reader.claude_transcripts[board_id] = path
        else:
            path = antigravity_sessions.find_transcript(native, board.antigravity_transcripts.get(board_id))
            if path is not None:
                reader.antigravity_transcripts[board_id] = path
        stamps.append((board_id, native, _file_stamp(path)))
    return reader, (provider, continuation.get('updated_at'), tuple(stamps))


class _SearchCache:
    def __init__(self):
        self.slots = BoundedSemaphore(2)
        self.lock = Lock()
        self.entries = OrderedDict()
        self.cost = 0

    def get(self, key):
        with self.lock:
            entry = self.entries.get(key)
            if entry is not None:
                self.entries.move_to_end(key)
                return entry[0]
        return None

    def put(self, key, messages):
        cost = sum(len(m.text) + len(m.folded) + 64 for m in messages)
        if cost > _CACHE_TEXT_BUDGET:
            return
        with self.lock:
            prior = self.entries.pop(key, None)
            if prior is not None:
                self.cost -= prior[1]
            self.entries[key] = (messages, cost)
            self.cost += cost
            while len(self.entries) > _CACHE_SESSIONS or self.cost > _CACHE_TEXT_BUDGET:
                _, (_, removed_cost) = self.entries.popitem(last=False)
                self.cost -= removed_cost


def _change_search_terms(change):
    yield change.get('change_summary')
    for commit in change.get('commits') or []:
        if isinstance(commit, dict):
            yield commit.get('subject')


def _deployment_source_terms(sources):
    for source in sources:
        if isinstance(source, dict):
            yield source.get('title')
            yield from _change_search_terms(source)
        elif isinstance(source, str):
            yield source


def _session_messages(board, task, cache, deadline):
    sid = task['session_id']
    if task.get('is_repo_integrator'):
        from tatai.core.transcripts import read_transcript

        messages = []
        for row in read_transcript(board, sid).get('messages', []):
            if time.monotonic() >= deadline:
                return ()
            if row.get('kind') in {'worktree_deploy_event', 'worktree_integration_event'}:
                text = ' '.join(str(value) for value in (
                    row.get('source_title'), row.get('branch_name'), row.get('target_branch'),
                    row.get('target_commit') or row.get('merged_commit'), row.get('text'),
                    *_change_search_terms(row), *_deployment_source_terms(row.get('source_sessions') or []),
                ) if value)
                row = {**row, 'role': 'event', 'text': text}
            if message := _index_message(row):
                messages.append(message)
        return messages
    has_history = teams.has_team_history(sid)
    ledger_stamp = teams.ledger_stamp(sid) if has_history else None
    info = teams.get_team_session(sid, allow_migration=False) if has_history else None
    state = (info or {}).get('state') or {}
    target = teams.resolve_single_model_target(sid) if has_history else None
    sources = []
    if not (task.get('is_team_root') or state.get('virtual_root')):
        sources.append((sid, task))
    if target and target != sid:
        with board.lock:
            target_task = dict(board.sessions.get(target) or {})
        if target_task:
            sources.append((target, target_task))
    native_sources = [(native_sid, *_native_reader(board, native_sid, native_task))
                      for native_sid, native_task in sources]
    key = (sid, ledger_stamp, turn_triggers.trigger_write_rev(),
           tuple((native_sid, stamp) for native_sid, _, stamp in native_sources))
    cached = cache.get(key)
    if cached is not None:
        return cached

    entries = teams.list_ledger_entries(sid) if has_history else []
    ledger_rows = []
    for entry in entries:
        if time.monotonic() >= deadline:
            return ()
        role = _LEDGER_ROLES.get(entry['entry_kind'])
        if role is None:
            continue
        meta = entry.get('meta') or {}
        imported = meta.get('single_model_message') or {}
        if meta.get('gate_rework') and 'user_note' not in meta:
            _, _, note = entry['text'].partition('\n我的补充要求：')
            if note:
                meta = {**meta, 'user_note': note}
        ledger_rows.append({
            **imported, 'entry_kind': entry['entry_kind'], 'role': role, 'text': entry['text'], 'team_meta': meta,
            'request_id': meta.get('request_id') or imported.get('request_id'),
            'trigger': meta.get('trigger') or imported.get('trigger'),
            'timestamp': imported.get('timestamp') or entry.get('created_at'),
        })
    messages = []
    for row in turn_triggers.project_system_trigger_messages(board, sid, ledger_rows):
        if time.monotonic() >= deadline:
            return ()
        if (message := _index_message(row, raw_prompt=True)) is not None:
            messages.append(message)
    ledger_copies = Counter((m.role, m.text) for m in messages)
    baseline = state.get('single_model_baseline_count')
    cutoff = state.get('disabled_at') or max((e['created_at'] for e in entries), default=0)
    for native_sid, reader, stamp in native_sources:
        if time.monotonic() >= deadline:
            return ()
        raw = get_adapter(stamp[0]).read_messages(reader, native_sid).get('messages') or ()
        if native_sid != sid and isinstance(baseline, int):
            raw = raw[baseline:]
        for item in turn_triggers.project_system_trigger_messages(board, native_sid, raw):
            if time.monotonic() >= deadline:
                return ()
            message = _index_message(item)
            if message is None:
                continue
            if native_sid != sid and not isinstance(baseline, int) and message.epoch <= cutoff:
                continue
            identity = (message.role, message.text)
            if ledger_copies[identity]:
                ledger_copies[identity] -= 1
            else:
                messages.append(message)
    indexed = tuple(messages)
    if time.monotonic() < deadline:
        cache.put(key, indexed)
    return indexed


def _snippet(message, terms):
    text = message.text
    position = min(message.folded.index(term) for term in terms)
    if len(text) != len(message.folded):
        # Case folding may expand one code point (for example ß → ss).
        for index, char in enumerate(text):
            position -= len(char.casefold())
            if position < 0:
                position = index
                break
    start = max(0, min(position - 32, len(text) - 112))
    end = start + 112
    return ('…' if start else '') + text[start:end] + ('…' if end < len(text) else '')


def _match(sid, messages, terms, deadline):
    seen = set()
    count = 0
    best = None
    for index, message in enumerate(messages):
        if time.monotonic() >= deadline:
            return None
        found = [term for term in terms if term in message.folded]
        if found:
            count += 1
            seen.update(found)
            rank = (len(found) == len(terms), message.epoch, index)
            if best is None or rank > best[0]:
                best = (rank, message, found)
    if len(seen) != len(terms):
        return None
    _, message, found = best
    return {'session_id': sid, 'match_count': count, 'snippet': _snippet(message, found),
            'role': message.role, 'timestamp': message.timestamp}


def _scan(board, cache, terms, limit, include_archived, deadline, output):
    truncated = True
    try:
        candidates = _visible_sessions(board, include_archived)
        count = 0
        for index, task in enumerate(candidates):
            if time.monotonic() >= deadline:
                return
            try:
                messages = _session_messages(board, task, cache, deadline)
            except (OSError, sqlite3.Error):
                # A disappearing or temporarily locked source should not hide later sessions.
                continue
            match = _match(task['session_id'], messages, terms, deadline)
            if time.monotonic() >= deadline:
                return
            if match is not None:
                match.update(
                    title=clean_automatic_title(task.get('custom_title')) or clean_automatic_title(task.get('title')),
                    project_name=task.get('project_name') or '',
                    provider=task.get('provider') or '',
                )
                if task.get('is_repo_integrator'):
                    match['is_repo_integrator'] = True
                output.put(match)
                count += 1
                if count == limit:
                    truncated = index + 1 < len(candidates)
                    return
        truncated = False
    finally:
        cache.slots.release()
        output.put(truncated)


def search_sessions(board, query, *, limit=50, include_archived=False, budget=SEARCH_BUDGET_SECONDS):
    """Return activity-ordered matches, yielding partial results at the deadline."""
    query = query.strip()
    terms = set(word.casefold() for word in query.split()[:8])
    result = {'query': query, 'matches': [], 'truncated': False}
    if not terms:
        return result
    deadline = time.monotonic() + budget
    with board.lock:
        cache = getattr(board, '_session_search_cache', None)
        if cache is None:
            cache = board._session_search_cache = _SearchCache()
    if not cache.slots.acquire(blocking=False):
        return dict(result, truncated=True)
    output = Queue()
    # A slow host file or SQLite read can outlast the request. Bound the number
    # of these workers and let the HTTP handler return what has already landed.
    worker = Thread(target=_scan, args=(board, cache, terms, limit, include_archived, deadline, output), daemon=True)
    try:
        worker.start()
    except RuntimeError:
        cache.slots.release()
        return dict(result, truncated=True)
    while True:
        try:
            item = output.get(timeout=max(0, deadline - time.monotonic()))
        except Empty:
            return dict(result, truncated=True)
        if isinstance(item, bool):
            return dict(result, truncated=item)
        result['matches'].append(item)
