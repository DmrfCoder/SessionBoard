"""The board itself: the HTTP server object that holds every observed session, follow-up state and
read/archive marks, restores them at start-up and persists them, plus the observation window."""
from collections import deque
from contextlib import nullcontext
import copy
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import antigravity_sessions
from app_questions import QuestionService
import app_server_bridge
from app_server_bridge import aiden_gateway_models, aiden_model_usage_limits, query_app_server
import claude_sessions
import cli_continuations
from cli_turn_runner import _friendly_turn_error
from confirmation_gate import bind_board_turn, cancel_board_request, finish_board_execution, finish_board_restatement, pending_board_request
import followup_outbox
import observed_sessions
import session_hosts

from tatai import identity, paths
from tatai import storage
from tatai.core import cli_restart_resume, schedule_store
from tatai.core.dispatch import dispatch_ready_cli_followups, wake_worktree_waiters
from tatai.core.followup_state import _clear_settled_followup, has_queued_followups, pending_cli_followups, restore_queued_cli_followups, single_model_task_view
from tatai.core.ids import SESSION_ID_RE
from tatai.core.observed import persist_observed
from tatai.core.permissions import PERMISSIONS_FILENAME, PermissionSettings, create_board_approvals
from tatai.core.prompts import clean_automatic_title, editable_prompt
from tatai.core.quota_usage import QuotaUsage
from tatai.hosts.codex.app import cached_codex_suggestions
from tatai.remote import routes as remote_routes
from tatai.remote.settings import (
    RESTART_KEYS as REMOTE_RESTART_KEYS,
    default_remote_settings,
    load_remote_settings,
    save_remote_settings,
    validate_remote_settings,
)
from tatai.remote.storage import StorageError as RemoteStorageError
from tatai.storage.db import effective_observed_db_signature, observed_domain_revision
from tatai.web.auth import AuthManager, load_or_create_connector_token, load_or_create_session_secret

_INITIAL_CREATED_THREADS_FILE = paths.CREATED_THREADS_FILE
_INITIAL_READ_MARKERS_FILE = paths.READ_MARKERS_FILE
_INITIAL_ARCHIVED_FILE = paths.ARCHIVED_FILE
_INITIAL_FOLLOWUP_REQUESTS_FILE = paths.FOLLOWUP_REQUESTS_FILE
_LOG = logging.getLogger(__name__)
CLIENT_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
_TURN_SOURCE_PREFS = 'observed_turn_source'
_BACKGROUND_ACTIVITY_FIELDS = ('_active_background_turn_kind', '_bg_prev_activity_at', '_bg_prev_app_unread')

_PERSISTABLE_KEYS = (
    frozenset(observed_sessions.TEXT_FIELDS)
    | frozenset(observed_sessions.NUMBER_FIELDS)
    | frozenset(observed_sessions.BOOL_FIELDS)
    | frozenset({'provider', 'status', 'origin', 'endpoint', 'sub_origin', 'session_id', 'last_turn_trigger_kind',
                 *_BACKGROUND_ACTIVITY_FIELDS})
)
_OBSERVER_NOTIFY_KEYS = frozenset({
    'status', 'turn_id', 'last_event', 'last_error', 'completed_at',
    'last_activity_at', 'updated_at', 'title', 'observed_by_board',
    'created_by_board', 'provider', 'project_name', 'cwd',
})
_EVENT_ROW_KEYS = _OBSERVER_NOTIFY_KEYS | frozenset({
    'session_id', 'endpoint', 'subagent_activity_at', 'active_subagents', 'app_unread', 'unread',
    'status_pending', 'stop_requested', 'launch_id', 'worktree_deploy_source', 'is_team_worker',
    'native_session_id', 'turn_started_at', 'prompt_at', 'total_tokens', 'current_turn_tokens',
    'current_turn_usage', 'last_turn_duration_ms', 'last_turn_tokens', 'last_turn_usage', 'is_team_root',
    'origin', 'sub_origin', 'prompt', 'last_user_input', 'completed_at', 'model', 'effort',
    'desktop_awaiting_question', 'needs_input', 'awaiting_question', 'awaiting', 'needs_approval', 'pending_approvals',
})


class SessionRestoreStorageError(storage.StorageError):
    """A persistent session could not be read; callers must not report a 404."""


def _removal_caller_source():
    frame = sys._getframe(1)
    try:
        while frame is not None:
            owner = frame.f_locals.get('self')
            if not isinstance(owner, _TrackedSessionsMap) and frame.f_code.co_name not in {
                '_removal_caller_source', '_log_session_removal', 'remove_session_row', 'remove_session',
            }:
                path = Path(frame.f_code.co_filename)
                try:
                    filename = str(path.relative_to(Path(__file__).resolve().parents[2]))
                except ValueError:
                    filename = path.name
                return f'{filename}:{frame.f_lineno}:{frame.f_code.co_name}'
            frame = frame.f_back
        return 'unknown'
    finally:
        del frame


def _log_session_removal(sid, row, *, reason, source=None, excluded=None):
    provider = (row.get('provider') or 'codex') if isinstance(row, dict) else 'codex'
    log = _LOG.warning if reason.startswith('direct_') or reason == 'codex_stale_missing_rollout' else _LOG.info
    args = (sid, provider, reason, source or _removal_caller_source())
    message = 'session_removed_from_memory session_id=%s provider=%s reason=%s source=%s'
    if excluded is not None:
        message += ' excluded=%s'
        args += (excluded,)
    log(message, *args)


def remove_session_row(sessions, sid, *, reason, source=None, excluded=None):
    """Remove a present row with a reason, including lightweight plain-dict test servers."""
    if isinstance(sessions, _TrackedSessionsMap):
        return sessions.remove(sid, reason=reason, source=source, excluded=excluded)
    sentinel = object()
    row = sessions.pop(sid, sentinel)
    if row is sentinel:
        return None
    _log_session_removal(sid, row, reason=reason, source=source, excluded=excluded)
    return row


class _TrackedSessionRow(dict):
    """Session row dict that marks its owning `_TrackedSessionsMap` dirty on persistable mutations."""

    __slots__ = ('_sid', '_owner', '_backing')

    def __init__(self, sid, owner, *args, backing=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._sid = sid
        self._owner = owner
        self._backing = backing

    def _sync_from_backing(self):
        backing = self._backing
        if backing is None or backing == self:
            return
        removed = [k for k in self if k not in backing]
        for k in removed:
            dict.__delitem__(self, k)
            self._owner._on_row_mutated(self._sid, k, None, deleted=True)
        for k, v in list(backing.items()):
            if k not in self:
                dict.__setitem__(self, k, v)
                self._owner._on_row_mutated(self._sid, k, v, deleted=False)
            else:
                old = dict.__getitem__(self, k)
                if not (old is v or (type(old) is type(v) and old == v)):
                    dict.__setitem__(self, k, v)
                    self._owner._on_row_mutated(self._sid, k, v, deleted=False)

    def __deepcopy__(self, memo):
        self._sync_from_backing()
        copied = {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in self.items()}
        memo[id(self)] = copied
        return copied

    def __setitem__(self, key, value):
        if self._backing is not None:
            self._sync_from_backing()
        if key in self:
            old = self[key]
            if old is value or (type(old) is type(value) and old == value):
                return
        super().__setitem__(key, value)
        if self._backing is not None:
            dict.__setitem__(self._backing, key, value)
        self._owner._on_row_mutated(self._sid, key, value, deleted=False)

    def __delitem__(self, key):
        if self._backing is not None:
            self._sync_from_backing()
        super().__delitem__(key)
        if self._backing is not None:
            self._backing.pop(key, None)
        self._owner._on_row_mutated(self._sid, key, None, deleted=True)

    def pop(self, key, *args):
        if self._backing is not None:
            self._sync_from_backing()
        if len(args) > 1:
            raise TypeError(f'pop expected at most 2 arguments, got {1 + len(args)}')
        if key in self:
            val = super().pop(key)
            if self._backing is not None:
                self._backing.pop(key, None)
            self._owner._on_row_mutated(self._sid, key, None, deleted=True)
            return val
        if args:
            return args[0]
        raise KeyError(key)

    def popitem(self):
        if self._backing is not None:
            self._sync_from_backing()
        key, val = super().popitem()
        if self._backing is not None:
            self._backing.pop(key, None)
        self._owner._on_row_mutated(self._sid, key, None, deleted=True)
        return key, val

    def clear(self):
        if self._backing is not None:
            self._sync_from_backing()
        if not self:
            return
        keys = list(self.keys())
        super().clear()
        if self._backing is not None:
            self._backing.clear()
        for key in keys:
            self._owner._on_row_mutated(self._sid, key, None, deleted=True)

    def update(self, *args, **kwargs):
        other = dict(*args, **kwargs) if (args or kwargs) else {}
        for key, value in other.items():
            self[key] = value

    def setdefault(self, key, default=None):
        if self._backing is not None:
            self._sync_from_backing()
        if key in self:
            return self[key]
        self[key] = default
        return default

    def __ior__(self, other):
        self.update(other)
        return self


class _TrackedSessionsMap(dict):
    """Session map with automatic O(delta) dirty tracking, O(1) active/unread indices, and observers."""

    def __init__(self, initial=None, *, lock=None):
        super().__init__()
        self._owner_lock = lock
        self._dirty_lock = threading.Lock()
        self._mutation_revision = 0
        self._row_revisions = {}
        self._desktop_question_sids = set()
        self._dirty_observed_sids = set()
        self._active_sids = {}
        self._pending_sids = {}
        self._unread_sids = {}
        self._observers = []
        self._event_observer = None
        self._aliased_sids = set()
        if initial:
            self.update(initial)

    def _wrap_row(self, sid, value):
        if isinstance(value, _TrackedSessionRow) and value._owner is self and value._sid == sid:
            return value
        if isinstance(value, dict):
            backing = value if type(value) is dict else None
            return _TrackedSessionRow(sid, self, value, backing=backing)
        return value

    def _sync_sid(self, sid):
        with self._dirty_lock:
            if sid not in self._aliased_sids:
                return
        with self._owner_lock if self._owner_lock is not None else nullcontext():
            with self._dirty_lock:
                if sid not in self._aliased_sids:
                    return
                row = dict.get(self, sid)
            if isinstance(row, _TrackedSessionRow):
                row._sync_from_backing()
            else:
                with self._dirty_lock:
                    self._aliased_sids.discard(sid)

    def _sync_aliases(self, *, detach=False):
        with self._dirty_lock:
            if not self._aliased_sids:
                return
        with self._owner_lock if self._owner_lock is not None else nullcontext():
            with self._dirty_lock:
                sids = list(self._aliased_sids)
            if not sids:
                return
            for sid in sids:
                row = dict.get(self, sid)
                if isinstance(row, _TrackedSessionRow):
                    row._sync_from_backing()
                    if detach:
                        row._backing = None
            if detach:
                with self._dirty_lock:
                    self._aliased_sids.difference_update(sids)

    def clear_aliases(self):
        self._sync_aliases(detach=True)

    def _on_row_mutated(self, sid, key, value, *, deleted=False):
        with self._dirty_lock:
            self._mutation_revision += 1
            self._row_revisions[sid] = self._row_revisions.get(sid, 0) + 1
            row = dict.get(self, sid)
            if isinstance(row, dict) and row.get('provider') == 'antigravity' and row.get('desktop_awaiting_question'):
                self._desktop_question_sids.add(sid)
            else:
                self._desktop_question_sids.discard(sid)
        if self._event_observer is not None and key in _EVENT_ROW_KEYS:
            self._event_observer(sid)
        should_dirty = key in _PERSISTABLE_KEYS
        notify = key in _OBSERVER_NOTIFY_KEYS
        update_status = key == 'status'
        update_pending = key == 'status_pending'
        update_unread = key in ('app_unread', 'unread')
        update_provider = key == 'provider'
        if not (should_dirty or notify or update_status or update_pending or update_unread or update_provider):
            return
        observers = None
        with self._dirty_lock:
            if should_dirty:
                self._dirty_observed_sids.add(sid)
            if update_status or update_pending or update_unread or update_provider:
                row = dict.get(self, sid)
                if isinstance(row, dict):
                    provider = row.get('provider') or 'codex'
                    if update_status or update_provider:
                        if row.get('status') == 'running':
                            self._active_sids[sid] = provider
                        else:
                            self._active_sids.pop(sid, None)
                    if update_pending or update_provider:
                        if bool(row.get('status_pending')) is True:
                            self._pending_sids[sid] = provider
                        else:
                            self._pending_sids.pop(sid, None)
                    if update_unread or update_provider:
                        unread_val = row.get('app_unread')
                        if unread_val is None:
                            unread_val = row.get('unread')
                        if unread_val is True:
                            self._unread_sids[sid] = provider
                        else:
                            self._unread_sids.pop(sid, None)
            if notify and self._observers:
                observers = list(self._observers)
        if observers:
            for cb in observers:
                try:
                    cb(sid, 'updated')
                except Exception:
                    pass

    def _on_row_replaced(self, sid, row, *, existed):
        with self._dirty_lock:
            self._mutation_revision += 1
            previous = self._row_revisions.get(sid)
            self._row_revisions[sid] = self._mutation_revision if previous is None else previous + 1
            row = dict.get(self, sid)
            if isinstance(row, dict) and row.get('provider') == 'antigravity' and row.get('desktop_awaiting_question'):
                self._desktop_question_sids.add(sid)
            else:
                self._desktop_question_sids.discard(sid)
        if self._event_observer is not None:
            self._event_observer(sid)
        observers = None
        is_dict = isinstance(row, dict)
        provider = (row.get('provider') or 'codex') if is_dict else 'codex'
        is_running = is_dict and row.get('status') == 'running'
        is_pending = is_dict and bool(row.get('status_pending')) is True
        unread_val = (row.get('app_unread') if row.get('app_unread') is not None else row.get('unread')) if is_dict else False
        is_unread = unread_val is True
        with self._dirty_lock:
            self._dirty_observed_sids.add(sid)
            if is_running:
                self._active_sids[sid] = provider
            else:
                self._active_sids.pop(sid, None)
            if is_pending:
                self._pending_sids[sid] = provider
            else:
                self._pending_sids.pop(sid, None)
            if is_unread:
                self._unread_sids[sid] = provider
            else:
                self._unread_sids.pop(sid, None)
            if self._observers:
                observers = list(self._observers)
        if observers:
            kind = 'updated' if existed else 'added'
            for cb in observers:
                try:
                    cb(sid, kind)
                except Exception:
                    pass

    def _on_row_removed(self, sid, *, removed_row, reason, source=None, excluded=None):
        _log_session_removal(sid, removed_row, reason=reason, source=source, excluded=excluded)
        with self._dirty_lock:
            self._mutation_revision += 1
            self._row_revisions.pop(sid, None)
            row = dict.get(self, sid)
            if isinstance(row, dict) and row.get('provider') == 'antigravity' and row.get('desktop_awaiting_question'):
                self._desktop_question_sids.add(sid)
            else:
                self._desktop_question_sids.discard(sid)
        if self._event_observer is not None:
            self._event_observer(sid)
        observers = None
        with self._dirty_lock:
            self._aliased_sids.discard(sid)
            self._dirty_observed_sids.add(sid)
            self._active_sids.pop(sid, None)
            self._pending_sids.pop(sid, None)
            self._unread_sids.pop(sid, None)
            if self._observers:
                observers = list(self._observers)
        if observers:
            for cb in observers:
                try:
                    cb(sid, 'removed')
                except Exception:
                    pass

    def __getitem__(self, sid):
        self._sync_sid(sid)
        return super().__getitem__(sid)

    def get(self, sid, default=None):
        self._sync_sid(sid)
        return super().get(sid, default)

    def values(self):
        self._sync_aliases()
        return super().values()

    def items(self):
        self._sync_aliases()
        return super().items()

    def __setitem__(self, sid, value):
        row = self._wrap_row(sid, value)
        existed = sid in self
        super().__setitem__(sid, row)
        has_alias = isinstance(row, _TrackedSessionRow) and row._backing is not None
        with self._dirty_lock:
            if has_alias:
                self._aliased_sids.add(sid)
            else:
                self._aliased_sids.discard(sid)
        self._on_row_replaced(sid, row, existed=existed)

    def remove(self, sid, default=None, *, reason='unspecified', source=None, excluded=None):
        if sid not in self:
            return default
        val = super().pop(sid)
        self._on_row_removed(sid, removed_row=val, reason=reason, source=source, excluded=excluded)
        return val

    def __delitem__(self, sid):
        val = super().pop(sid)
        self._on_row_removed(sid, removed_row=val, reason='direct_del')

    def pop(self, sid, *args):
        if len(args) > 1:
            raise TypeError(f'pop expected at most 2 arguments, got {1 + len(args)}')
        if sid in self:
            return self.remove(sid, reason='direct_pop')
        if args:
            return args[0]
        raise KeyError(sid)

    def popitem(self):
        sid, val = super().popitem()
        self._on_row_removed(sid, removed_row=val, reason='direct_popitem')
        return sid, val

    def clear(self):
        rows = list(self.items())
        with self._dirty_lock:
            self._aliased_sids.clear()
            self._row_revisions.clear()
        super().clear()
        for sid, val in rows:
            self._on_row_removed(sid, removed_row=val, reason='direct_clear')

    def update(self, *args, **kwargs):
        other = dict(*args, **kwargs) if (args or kwargs) else {}
        for sid, val in other.items():
            self[sid] = val

    def setdefault(self, sid, default=None):
        if sid in self:
            return self[sid]
        self[sid] = default
        return self[sid]

    def __ior__(self, other):
        self.update(other)
        return self

    def row_revisions(self):
        self._sync_aliases()
        with self._dirty_lock:
            return dict(self._row_revisions)

    def mutation_revision(self):
        self._sync_aliases()
        with self._dirty_lock:
            return self._mutation_revision

    def desktop_question_session_ids(self):
        self._sync_aliases()
        with self._dirty_lock:
            return frozenset(self._desktop_question_sids)

    def drain_dirty_observed(self):
        self._sync_aliases(detach=True)
        with self._dirty_lock:
            dirty = set(self._dirty_observed_sids)
            self._dirty_observed_sids.clear()
            return dirty

    def restore_dirty_observed(self, sids):
        if not sids:
            return
        with self._dirty_lock:
            self._dirty_observed_sids.update(sids)

    def mark_dirty_observed(self, sid):
        if not sid:
            return
        with self._dirty_lock:
            self._dirty_observed_sids.add(sid)

    def _collect_active_locked(self, provider=None, *, include_pending=False):
        if provider is None:
            if not include_pending or not self._pending_sids:
                return frozenset(self._active_sids)
            return frozenset(self._active_sids.keys() | self._pending_sids.keys())
        result = {sid for sid, prov in self._active_sids.items() if prov == provider}
        if include_pending:
            result.update(sid for sid, prov in self._pending_sids.items() if prov == provider)
        return frozenset(result)

    def active_session_ids(self, provider=None, *, include_pending=False):
        with self._dirty_lock:
            if not self._aliased_sids:
                return self._collect_active_locked(provider, include_pending=include_pending)
        self._sync_aliases()
        with self._dirty_lock:
            return self._collect_active_locked(provider, include_pending=include_pending)

    def pending_session_ids(self, provider=None):
        with self._dirty_lock:
            if not self._aliased_sids:
                if provider is None:
                    return frozenset(self._pending_sids)
                return frozenset(sid for sid, prov in self._pending_sids.items() if prov == provider)
        self._sync_aliases()
        with self._dirty_lock:
            if provider is None:
                return frozenset(self._pending_sids)
            return frozenset(sid for sid, prov in self._pending_sids.items() if prov == provider)

    def unread_session_ids(self, provider=None):
        with self._dirty_lock:
            if not self._aliased_sids:
                if provider is None:
                    return frozenset(self._unread_sids)
                return frozenset(sid for sid, prov in self._unread_sids.items() if prov == provider)
        self._sync_aliases()
        with self._dirty_lock:
            if provider is None:
                return frozenset(self._unread_sids)
            return frozenset(sid for sid, prov in self._unread_sids.items() if prov == provider)

    def add_observer(self, cb):
        with self._dirty_lock:
            self._observers.append(cb)

        def _unsubscribe():
            with self._dirty_lock:
                try:
                    self._observers.remove(cb)
                except ValueError:
                    pass

        return _unsubscribe


class _TrackedExcludedSet(set):
    """Excluded-session set that notifies `_TrackedSessionsMap` whenever an ID is added or removed."""

    def __init__(self, sessions_map, iterable=()):
        super().__init__(iterable)
        self._sessions_map = sessions_map

    def _mark(self, sid):
        if isinstance(sid, str) and sid:
            self._sessions_map.mark_dirty_observed(sid)

    def add(self, elem):
        if elem not in self:
            super().add(elem)
            self._mark(elem)

    def update(self, *others):
        for other in others:
            for elem in other:
                self.add(elem)

    def discard(self, elem):
        if elem in self:
            super().discard(elem)
            self._mark(elem)

    def remove(self, elem):
        super().remove(elem)
        self._mark(elem)

    def pop(self):
        elem = super().pop()
        self._mark(elem)
        return elem

    def clear(self):
        items = list(self)
        super().clear()
        for elem in items:
            self._mark(elem)

    def difference_update(self, *others):
        for other in others:
            for elem in list(other):
                self.discard(elem)

    def __ior__(self, other):
        self.update(other)
        return self

    def __isub__(self, other):
        self.difference_update(other)
        return self


def _state_target(kind, current_path, initial_path):
    data_dir = storage.resolve_patched_data_dir(current_path, initial_path, paths.DATA_DIR)
    extra = {kind: Path(current_path)} if Path(current_path) != Path(initial_path) else None
    return data_dir, extra


def _persist_followup_request(session_id, request_id, now):
    directory, extra = _state_target(
        'followup_requests', paths.FOLLOWUP_REQUESTS_FILE, _INITIAL_FOLLOWUP_REQUESTS_FILE,
    )
    storage.record_followup_request(directory, session_id, request_id, now, extra_sources=extra)


def _system_boot_id():
    """Return host boot epoch seconds on macOS (sysctl) or Linux (/proc/stat btime), else None."""
    if sys.platform == 'darwin':
        try:
            boot = subprocess.check_output(['/usr/sbin/sysctl', '-n', 'kern.boottime'], text=True, timeout=1)
            match = re.search('sec = (\\d+)', boot)
            return int(match.group(1)) if match else None
        except (OSError, subprocess.SubprocessError, AttributeError, ValueError):
            return None
    if sys.platform.startswith('linux'):
        try:
            for line in Path('/proc/stat').read_text(encoding='ascii', errors='ignore').splitlines():
                if line.startswith('btime '):
                    return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            return None
    return None


def observation_boundary(now):
    """Keep the task window across service restarts, but reset after a host reboot."""
    boot_id = _system_boot_id()
    try:
        state = storage.get_kv(paths.DATA_DIR, 'observation_boundary')
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    if boot_id is not None and state.get('boot_id') == boot_id:
        value = state.get('observed_since')
        if isinstance(value, (int, float)) and boot_id <= value <= now:
            return float(value)
    previous_boot = state.get('boot_id') is not None and state.get('boot_id') != boot_id
    try:
        start = float(os.environ[identity.ENV_OBSERVED_SINCE]) if not previous_boot else now
    except (KeyError, ValueError):
        start = now
    if not (boot_id is not None and boot_id <= start <= now):
        start = now
    if boot_id is not None:
        storage.set_kv(paths.DATA_DIR, 'observation_boundary', {'boot_id': boot_id, 'observed_since': start})
    return start


class _BoardLock:
    """Release the board lock before running work requested during admission."""

    def __init__(self):
        self._lock = threading.RLock()
        self._pending = threading.local()

    def acquire(self, blocking=True, timeout=-1):
        return self._lock.acquire(blocking, timeout)

    def _is_owned(self):
        return self._lock._is_owned()

    def after_release(self, callback, *args):
        callbacks = getattr(self._pending, 'callbacks', None)
        if callbacks is None:
            callbacks = self._pending.callbacks = []
        callbacks.append((callback, args))

    def release(self):
        self._lock.release()
        callbacks = getattr(self._pending, 'callbacks', None)
        if callbacks and not self._lock._is_owned():
            self._pending.callbacks = None
            for callback, args in callbacks:
                callback(*args)

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


class _EventSessionMap(dict):
    """Report keyed changes without copying data or wrapping existing follow-up rows."""

    def __init__(self, initial, mark):
        super().__init__(initial)
        self._mark = mark
        self._revision = 0

    def __setitem__(self, sid, value):
        existed = sid in self
        previous = self.get(sid)
        super().__setitem__(sid, value)
        if not existed or value != previous:
            self._revision += 1
            self._mark(sid)

    def __delitem__(self, sid):
        super().__delitem__(sid)
        self._revision += 1
        self._mark(sid)

    def pop(self, sid, *default):
        existed = sid in self
        result = super().pop(sid, *default)
        if existed:
            self._revision += 1
            self._mark(sid)
        return result

    def popitem(self):
        sid, value = super().popitem()
        self._revision += 1
        self._mark(sid)
        return sid, value

    def clear(self):
        if self:
            super().clear()
            self._revision += 1
            self._mark(None)

    def update(self, *args, **kwargs):
        for sid, value in dict(*args, **kwargs).items():
            self[sid] = value

    def setdefault(self, sid, default=None):
        if sid not in self:
            self[sid] = default
        return self[sid]

    def __ior__(self, other):
        self.update(other)
        return self


_EVENT_SESSION_MAPS = (
    'rollout_paths', 'claude_transcripts', 'antigravity_transcripts', 'read_markers', 'viewed_markers',
    'archived_sessions', 'custom_titles', 'session_topics', 'session_dispatch_sources', 'followups', 'claude_stop_requests', 'antigravity_stop_requests',
)


class _BoardEventStreams(threading.Condition):
    """Count SSE streams while they are waiting for a change or heartbeat."""

    waiting = 0

    def wait(self, timeout=None):
        self.waiting += 1
        try:
            return super().wait(timeout)
        finally:
            self.waiting -= 1


VIEWER_ID_RE = re.compile(r'[A-Za-z0-9_-]{8,64}')
VIEWER_HEARTBEAT_TTL = 90.0


class Board(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def is_http_serving(self) -> bool:
        return self._http_serving.is_set()

    def serve_forever(self, poll_interval=0.5):
        self._http_serving.set()
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            self._http_serving.clear()

    def __init__(self, address, handler):
        self._http_serving = threading.Event()
        super().__init__(address, handler)
        self._client_disconnect_count = 0
        self._client_disconnect_lock = threading.Lock()
        self.booted_at = time.time()
        self.events = _BoardEventStreams()
        self.event_seq = 0
        self._event_change_log = deque(maxlen=128)
        self.peer_event_seq = 0
        self.peer_event_snapshots = {}
        self.lock = _BoardLock()
        self._capability_sync_lock = threading.RLock()
        self._todo_sink_lock = threading.Lock()
        self._todo_sink = None
        self._scheduler_lock = threading.RLock()
        self._scheduler = None
        self._deferred_auto_merge_arms = {}
        self.observed_since = observation_boundary(self.booted_at)
        self.sessions = _TrackedSessionsMap(lock=self.lock)
        self.observed_sessions_path = paths.DATA_DIR / 'observed-sessions.json'
        self.excluded_sessions = _TrackedExcludedSet(self.sessions)
        self._pending_observed_deletions = set()
        self._observed_initialized = False
        self._observed_async_enabled = False
        self._coalesce_cond = threading.Condition()
        self._coalesce_pending = False
        self._coalesce_first_at = 0.0
        self._coalesce_last_at = 0.0
        self._coalesce_debounce_s = 0.25
        self._coalesce_max_delay_s = 1.0
        self._coalesce_stop = False
        self._coalesce_thread = None
        self._hook_executor = None
        extra_sources = {}
        for kind, cur_path, init_path in (
            ('created_threads', paths.CREATED_THREADS_FILE, _INITIAL_CREATED_THREADS_FILE),
            ('read_markers', paths.READ_MARKERS_FILE, _INITIAL_READ_MARKERS_FILE),
            ('archived_sessions', paths.ARCHIVED_FILE, _INITIAL_ARCHIVED_FILE),
            ('followup_requests', paths.FOLLOWUP_REQUESTS_FILE, _INITIAL_FOLLOWUP_REQUESTS_FILE),
        ):
            cur = Path(cur_path)
            if cur != Path(init_path) and cur.parent == Path(paths.DATA_DIR):
                extra_sources[kind] = cur
        storage.ensure_migrated(paths.DATA_DIR, extra_sources=extra_sources or None)
        try:
            ct_dir, ct_extra = _state_target('created_threads', paths.CREATED_THREADS_FILE, _INITIAL_CREATED_THREADS_FILE)
            created = storage.load_created_threads(ct_dir, extra_sources=ct_extra)
            if isinstance(created, dict):
                self.sessions.update({
                    sid: task for (sid, task) in created.items()
                    if isinstance(task, dict) and SESSION_ID_RE.fullmatch(f'{sid}.jsonl')
                })
        except (OSError, ValueError):
            pass
        pruned_restored = False
        try:
            restored = observed_sessions.read(self.observed_sessions_path, restoring=True)
            ignored_bg = {
                sid for sid, row in restored.items()
                if sid not in self.sessions and observed_sessions.is_ignored_background_session(row)
            }
            if ignored_bg:
                pruned_restored = True
            self.excluded_sessions.update(cached_codex_suggestions(restored, self.sessions) | ignored_bg)
            for sid, row in restored.items():
                if sid in self.excluded_sessions:
                    continue
                if sid not in self.sessions or row['updated_at'] >= self.sessions[sid].get('updated_at', 0):
                    if (self.sessions.get(sid) or {}).get('is_team_root'):
                        row['is_team_root'] = True
                    self.sessions[sid] = row
            for sid, row in list(self.sessions.items()):
                restored_row = observed_sessions.metadata(row, restoring=True)
                fallback = {'codex': '未命名任务', 'claude': 'Claude 任务', 'antigravity': 'Antigravity 任务'}.get(restored_row['provider'])
                if fallback and restored_row.get('title'):
                    restored_row['title'] = clean_automatic_title(restored_row['title']) or fallback
                self.sessions[sid] = restored_row
        except (OSError, ValueError, TypeError) as exc:
            print('SessionBoard observation metadata unavailable: ' + str(exc)[:200], file=__import__('sys').stderr)
        try:
            self._restore_observed_turn_sources()
        except (OSError, ValueError, sqlite3.Error):
            _LOG.warning('Unable to restore observed turn sources', exc_info=True)
        pruned_created = False
        try:
            from tatai.hosts.antigravity.app import prune_phantom_antigravity_launches
            phantom_sids = prune_phantom_antigravity_launches(
                self.sessions,
                has_transcript=lambda nid: antigravity_sessions.find_transcript(nid) is not None,
            )
            if phantom_sids:
                for sid in phantom_sids:
                    removed = self.remove_session(sid, reason='antigravity_phantom_launch', source='Board.__init__')
                    if isinstance(removed, dict) and removed.get('created_by_board'):
                        pruned_created = True
                    self._pending_observed_deletions.add(sid)
                pruned_restored = True
        except Exception:
            pass
        for row in session_hosts.observed_sessions(provider='trae'):
            if row['provider'] != 'trae':
                continue
            sid = row['session_id']
            self.sessions[sid] = {
                'session_id': sid, 'provider': 'trae', 'native_session_id': row['native_session_id'],
                'title': (row['prompt'] or 'TRAE 任务').splitlines()[0][:120], 'cwd': row['cwd'],
                'project_name': Path(row['cwd']).name if row['cwd'] else '本地任务',
                'created_at': row['updated_at'], 'updated_at': row['updated_at'],
                'last_activity_at': row['updated_at'], 'turn_id': row['turn_id'],
                'status': 'running' if row['open'] else 'completed', 'observed_by_board': True,
                'status_pending': bool(row['open']), 'origin': 'app', 'endpoint': 'trae'}
        self.sessions.clear_aliases()
        self.rollout_paths = {}
        self.claude_transcripts = {}
        self.antigravity_transcripts = {}
        self.transcripts = {}
        self.followups = {}
        self.questions = QuestionService()
        self.models = []
        self.models_updated_at = 0
        self.usage_limits = None
        self.usage_updated_at = 0
        self.aiden_usage_limits = None
        self.aiden_usage_updated_at = 0
        self.quota_usage = QuotaUsage()
        self._observed_save_lock = threading.Lock()
        self._created_threads_save_lock = threading.Lock()
        self.worktree_dispatch_lock = threading.Lock()
        self.worktree_gc_lock = threading.Lock()
        self._team_native_resume_stop = threading.Event()
        self.transcript_lock = threading.RLock()
        self.usage_lock = threading.Lock()
        self.aiden_usage_lock = threading.Lock()
        self.token = secrets.token_urlsafe(32)
        self.connector_token = load_or_create_connector_token(paths.DATA_DIR)
        self.session_secret = load_or_create_session_secret(paths.DATA_DIR)
        self.auth = AuthManager(board_token=self.token, connector_token=self.connector_token,
                                session_secret=self.session_secret)
        self._relay_lock = threading.RLock()
        self._relay_service = None
        self._relay_settings = None
        self._relay_settings_error = None
        self._relay_runtime_options = {}
        self._share_store = None
        self._share_store_dir = None
        self._peer_hub_lock = threading.RLock()
        self._peer_hub = None
        self._peer_hub_dir = None
        self._peer_hub_options = {}
        self._local_viewers = {}
        self._local_viewer_active = False
        self._viewer_timer = None
        self._viewer_timer_at = None
        self._feishu_lock = threading.RLock()
        self._feishu_service = None
        self._feishu_runtime_options = {}
        self._legacy_feishu_stoppers = []
        self.permissions = PermissionSettings(paths.DATA_DIR / PERMISSIONS_FILENAME, board=self)
        self.approvals = create_board_approvals(self, self.permissions)
        if pruned_created:
            try:
                self.save_created_threads()
            except Exception:
                pass
        elif pruned_restored:
            try:
                persist_observed(self)
            except Exception:
                pass
        try:
            rm_dir, rm_extra = _state_target('read_markers', paths.READ_MARKERS_FILE, _INITIAL_READ_MARKERS_FILE)
            markers = storage.load_read_markers(rm_dir, extra_sources=rm_extra)
            self.read_markers = markers if isinstance(markers, dict) else {}
        except (OSError, ValueError):
            self.read_markers = {}
        try:
            self.viewed_markers = storage.load_viewed_markers(paths.DATA_DIR)
        except (OSError, ValueError):
            self.viewed_markers = {}
        try:
            ar_dir, ar_extra = _state_target('archived_sessions', paths.ARCHIVED_FILE, _INITIAL_ARCHIVED_FILE)
            archived = storage.load_archived_sessions(ar_dir, extra_sources=ar_extra)
            self.archived_sessions = {k: v for k, v in archived.items() if isinstance(v, (int, float))} if isinstance(archived, dict) else {}
        except (OSError, ValueError):
            self.archived_sessions = {}
        try:
            fr_dir, fr_extra = _state_target('followup_requests', paths.FOLLOWUP_REQUESTS_FILE, _INITIAL_FOLLOWUP_REQUESTS_FILE)
            requests = storage.load_followup_requests(fr_dir, extra_sources=fr_extra)
            self.followup_requests = requests if isinstance(requests, dict) else {}
        except (OSError, ValueError):
            self.followup_requests = {}
        try:
            from tatai.web.handlers.sessions import load_custom_titles, load_pinned_sessions, load_session_topics
            from tatai.core.dispatch_provenance import load_session_dispatch_sources
            # Load into private state before the server begins serving requests.
            preferences = SimpleNamespace(lock=nullcontext())
            load_custom_titles(preferences)
            load_pinned_sessions(preferences)
            load_session_topics(preferences)
            load_session_dispatch_sources(preferences)
            del preferences.lock
            vars(self).update(vars(preferences))
        except (OSError, ValueError):
            vars(self).setdefault('custom_titles', {})
            vars(self).setdefault('pinned_sessions', {})
            vars(self).setdefault('session_topics', {})
            vars(self).setdefault('session_dispatch_sources', {})
        self._init_event_tracking()
        try:
            restore_queued_cli_followups(self)
        except Exception:
            pass
        try:
            from tatai.core import team_orchestrator
            team_orchestrator.reconcile_interrupted_team_sessions(self)
            self.flush_deferred_created_thread_settlements()
        except Exception:
            pass

        from tatai.core import worktree_queue
        from tatai.core.worktree import reconcile_worktrees
        from tatai.storage.stores import WorktreeStore
        from tatai.web.handlers.worktree import (
            dispatch_idle_worktree_gc, reconcile_worktree_dispatch, restore_worktree_waiters,
        )
        self.worktree_store = WorktreeStore(paths.DATA_DIR)
        try:
            merging = {
                row['session_id']: row['meta']['auto_merge']
                for row in self.worktree_store.list_worktrees()
                if row['managed_by_tower'] and (row['meta'].get('auto_merge') or {}).get('state') == 'merging'
            }
            reconcile_worktrees(self.worktree_store)
            reconcile_worktree_dispatch(self, merging)
        except Exception as exc:
            print('Worktree checkout recovery failed: ' + str(exc)[:200], file=__import__('sys').stderr)
        try:
            worktree_queue.reconcile_wait_queue(self.worktree_store)
            restore_worktree_waiters(self)
        except Exception as exc:
            print('Worktree queue recovery failed: ' + str(exc)[:200], file=__import__('sys').stderr)
        try:
            reconcile_active_watch_unread(self)
        except Exception as exc:
            print('Watch unread recovery failed: ' + str(exc)[:200], file=__import__('sys').stderr)
        try:
            dispatch_idle_worktree_gc(self, force=True)
        except Exception as exc:
            print('Worktree idle cleanup failed: ' + str(exc)[:200], file=__import__('sys').stderr)
        try:
            cli_restart_resume.reconcile_interrupted_cli_turns(self)
        except (OSError, sqlite3.Error):
            _LOG.exception('CLI restart recovery initialization failed')

    def mark_observed_deleted(self, *sids):
        """Queue observed-session IDs for removal on the next `save_observed_sessions()` without blacklisting them."""
        with self.lock:
            pending = getattr(self, '_pending_observed_deletions', None)
            if not isinstance(pending, set):
                pending = self._pending_observed_deletions = set()
            for sid in sids:
                if isinstance(sid, str) and sid:
                    pending.add(sid)
                    self.notify_todo_sink('notify_session_deleted', sid)

    def todo_sink_service(self):
        from tatai.core.todo_sink.service import TodoSinkService

        with self._todo_sink_lock:
            if self._todo_sink is None:
                self._todo_sink = TodoSinkService(self)
            return self._todo_sink

    def start_todo_sink(self):
        self.todo_sink_service().start()

    def stop_todo_sink(self):
        try:
            service = getattr(self, '_todo_sink', None)
            if service is not None:
                service.stop()
        except Exception:
            pass

    def notify_todo_sink(self, method_name, *args, **kwargs):
        try:
            service = getattr(self, '_todo_sink', None)
            if service is not None:
                getattr(service, method_name)(*args, **kwargs)
        except Exception:
            pass

    def add_session_observer(self, cb):
        """Register an in-process observer callback `(sid, event_kind)` on `self.sessions`."""
        sessions = getattr(self, 'sessions', None)
        if isinstance(sessions, _TrackedSessionsMap):
            return sessions.add_observer(cb)
        return lambda: None

    def session_row_revisions(self):
        with self.lock:
            return self.sessions.row_revisions() if isinstance(self.sessions, _TrackedSessionsMap) else None

    def memory_state_revision(self):
        with self.lock:
            if not isinstance(self.sessions, _TrackedSessionsMap):
                return None
            maps = tuple(getattr(self, name, None) for name in _EVENT_SESSION_MAPS)
            if not all(isinstance(value, _EventSessionMap) for value in maps):
                return None
            return (self.sessions.mutation_revision(), tuple(value._revision for value in maps))

    def desktop_question_session_ids(self):
        method = getattr(self.sessions, 'desktop_question_session_ids', None)
        return method() if callable(method) else None

    def active_session_ids(self, provider=None, *, include_pending=False):
        """Return currently running (and optionally `status_pending`) session IDs in O(1) when tracked."""
        sessions = getattr(self, 'sessions', None)
        if isinstance(sessions, _TrackedSessionsMap):
            return sessions.active_session_ids(provider=provider, include_pending=include_pending)
        with self.lock:
            return frozenset(
                sid for sid, row in (sessions or {}).items()
                if isinstance(row, dict)
                and (row.get('status') == 'running' or (include_pending and bool(row.get('status_pending')) is True))
                and (provider is None or (row.get('provider') or 'codex') == provider)
            )

    def pending_session_ids(self, provider=None):
        """Return sessions with `status_pending=True` in O(1) when tracked."""
        sessions = getattr(self, 'sessions', None)
        if isinstance(sessions, _TrackedSessionsMap):
            return sessions.pending_session_ids(provider=provider)
        with self.lock:
            return frozenset(
                sid for sid, row in (sessions or {}).items()
                if isinstance(row, dict) and bool(row.get('status_pending')) is True
                and (provider is None or (row.get('provider') or 'codex') == provider)
            )

    def unread_session_ids(self, provider=None):
        """Return currently unread session IDs in O(1) when tracked."""
        sessions = getattr(self, 'sessions', None)
        if isinstance(sessions, _TrackedSessionsMap):
            return sessions.unread_session_ids(provider=provider)
        with self.lock:
            return frozenset(
                sid for sid, row in (sessions or {}).items()
                if isinstance(row, dict)
                and (row.get('app_unread') is True or (row.get('app_unread') is None and row.get('unread') is True))
                and (provider is None or (row.get('provider') or 'codex') == provider)
            )

    def start_async_persistence(self, debounce_s=0.25, max_delay_s=1.0):
        """Start the background coalesced writer for observed-session persistence."""
        with self._coalesce_cond:
            self._coalesce_debounce_s = max(0.0, float(debounce_s))
            self._coalesce_max_delay_s = max(self._coalesce_debounce_s, float(max_delay_s))
            self._coalesce_stop = False
            self._observed_async_enabled = True
            if self._coalesce_thread is not None and self._coalesce_thread.is_alive():
                self._coalesce_cond.notify_all()
                return
            thread = threading.Thread(
                target=self._observed_writer_loop,
                name='observed-writer',
                daemon=True,
            )
            self._coalesce_thread = thread
            thread.start()

    def _observed_writer_loop(self):
        while True:
            with self._coalesce_cond:
                while not self._coalesce_pending and not self._coalesce_stop:
                    self._coalesce_cond.wait()
                if self._coalesce_stop and not self._coalesce_pending:
                    return
                while self._coalesce_pending and not self._coalesce_stop:
                    now = time.monotonic()
                    debounce_deadline = self._coalesce_last_at + self._coalesce_debounce_s
                    max_deadline = self._coalesce_first_at + self._coalesce_max_delay_s
                    deadline = min(debounce_deadline, max_deadline)
                    remaining = deadline - now
                    if remaining <= 0:
                        break
                    self._coalesce_cond.wait(timeout=remaining)
                self._coalesce_pending = False
                self._coalesce_first_at = 0.0
                self._coalesce_last_at = 0.0
                stopping = self._coalesce_stop
            try:
                self.save_observed_sessions()
            except Exception as exc:
                print('SessionBoard async observed save failed: ' + str(exc)[:200], file=sys.stderr)
            if stopping:
                return

    def schedule_observed_save(self):
        """Schedule a coalesced async save when enabled, or flush synchronously in unit tests."""
        if not getattr(self, '_observed_async_enabled', False):
            self.save_observed_sessions()
            return
        now = time.monotonic()
        with self._coalesce_cond:
            if not self._observed_async_enabled or self._coalesce_stop:
                run_sync = True
            else:
                run_sync = False
                if not self._coalesce_pending:
                    self._coalesce_pending = True
                    self._coalesce_first_at = now
                self._coalesce_last_at = now
                self._coalesce_cond.notify_all()
        if run_sync:
            self.save_observed_sessions()

    def flush_observed_sessions(self, timeout=5.0):
        """Synchronously flush all dirty observed-session rows."""
        cond = getattr(self, '_coalesce_cond', None)
        if cond is not None:
            with cond:
                self._coalesce_pending = False
                self._coalesce_first_at = 0.0
                self._coalesce_last_at = 0.0
        self.save_observed_sessions()

    def stop_async_persistence(self, timeout=5.0):
        """Stop the background coalesced writer and flush any remaining dirty rows."""
        cond = getattr(self, '_coalesce_cond', None)
        thread = None
        if cond is not None:
            with cond:
                self._observed_async_enabled = False
                self._coalesce_stop = True
                self._coalesce_pending = False
                thread = self._coalesce_thread
                cond.notify_all()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if cond is not None:
            with cond:
                if self._coalesce_thread is thread and (thread is None or not thread.is_alive()):
                    self._coalesce_thread = None
        self.save_observed_sessions()

    def start_hook_post_executor(self, max_workers=2):
        """Start the bounded per-session FIFO executor for post-response Hook I/O."""
        from tatai.core.hook_executor import HookPostResponseExecutor
        executor = getattr(self, '_hook_executor', None)
        if executor is None:
            executor = HookPostResponseExecutor(max_workers=max_workers)
            self._hook_executor = executor
        executor.start()
        return executor

    def drain_hook_post_io(self, timeout=5.0):
        """Wait for all queued and active post-response Hook I/O tasks to finish."""
        executor = getattr(self, '_hook_executor', None)
        if executor is None:
            return True
        return executor.drain(timeout=timeout)

    def stop_hook_post_executor(self, timeout=5.0):
        """Drain and stop the post-response Hook I/O executor."""
        executor = getattr(self, '_hook_executor', None)
        if executor is None:
            return True
        return executor.stop(timeout=timeout)

    def _save_observed_snapshot_locked(self):
        raw_rows = [
            dict(row) for row in self.sessions.values()
            if not row.get('_worktree_wait_placeholder')
        ]
        pending_all = getattr(self, '_pending_observed_deletions', None)
        if isinstance(pending_all, set):
            pending_deletions = set(pending_all)
            pending_all.clear()
        else:
            pending_deletions = set()
        pending_deletions.difference_update(self.sessions.keys())
        excluded = set(self.excluded_sessions) | pending_deletions
        dirty_sids = self.sessions.drain_dirty_observed() if isinstance(self.sessions, _TrackedSessionsMap) else set()
        return raw_rows, pending_deletions, excluded, dirty_sids

    def _restore_observed_turn_sources(self):
        from tatai.web.handlers.worktree import BACKGROUND_SILENT_HANDOFF_TRIGGERS

        self._saved_turn_sources = {}
        for sid, prefs in storage.get_all_session_prefs(paths.DATA_DIR, _TURN_SOURCE_PREFS).items():
            source = prefs.get('turn_source')
            task = self.sessions.get(sid)
            if not isinstance(source, dict) or task is None or source.get('prompt_at') != task.get('prompt_at'):
                continue
            kind = source.get('kind')
            if not isinstance(kind, str) or kind not in BACKGROUND_SILENT_HANDOFF_TRIGGERS | {'human'}:
                continue
            task['last_turn_trigger_kind'] = kind
            if task.get('status') == 'running' and source.get('active') and kind != 'human':
                task.update(_active_background_turn_kind=kind,
                            _bg_prev_activity_at=source.get('activity_at'),
                            _bg_prev_app_unread=bool(source.get('app_unread')))
            self._saved_turn_sources[sid] = source

    def _restore_observed_dirty(self, dirty_sids, pending_deletions):
        if not dirty_sids and not pending_deletions:
            return
        with self.lock:
            if dirty_sids and isinstance(self.sessions, _TrackedSessionsMap):
                self.sessions.restore_dirty_observed(dirty_sids)
            if pending_deletions:
                pending = getattr(self, '_pending_observed_deletions', None)
                if not isinstance(pending, set):
                    pending = self._pending_observed_deletions = set()
                pending.update(s for s in pending_deletions if s not in self.sessions)

    def _save_observed_sessions_untracked(self, db_and_wal_signature, file_signature):
        with self.lock:
            raw_rows = [
                dict(row) for row in self.sessions.values()
                if not row.get('_worktree_wait_placeholder')
            ]
            pending_deletions = set(getattr(self, '_pending_observed_deletions', ()) or ())
            # Never delete a session that is currently live in memory.
            pending_deletions.difference_update(self.sessions.keys())
            excluded = set(self.excluded_sessions) | pending_deletions
            obs_path = Path(self.observed_sessions_path)
            save_lock = getattr(self, '_observed_save_lock', None)
            if save_lock is None:
                save_lock = self._observed_save_lock = threading.Lock()

        rows_by_sid = {}
        for row in raw_rows:
            try:
                sanitized = observed_sessions.metadata(row)
            except ValueError:
                continue
            rows_by_sid[sanitized['session_id']] = sanitized

        with save_lock:
            is_sqlite = obs_path.name == observed_sessions.STANDARD_FILENAME
            if is_sqlite:
                storage_sig = ('sqlite', str(obs_path.parent), effective_observed_db_signature(obs_path.parent))
            else:
                storage_sig = ('json', str(obs_path), file_signature(obs_path))

            prev_map = getattr(self, '_last_saved_observed_map', None)
            prev_excluded = getattr(self, '_last_saved_observed_excluded', None)
            prev_sig = getattr(self, '_last_observed_save_sig', None)

            if prev_map is not None and prev_sig == storage_sig:
                changed_rows = []
                next_map = dict(prev_map)
                for sid, item in rows_by_sid.items():
                    prev_item = prev_map.get(sid)
                    if prev_item is None:
                        changed_rows.append(item)
                        next_map[sid] = item
                    elif prev_item != item:
                        # Avoid out-of-order stale snapshots regressing a newer write.
                        if item.get('updated_at', 0) >= prev_item.get('updated_at', 0):
                            changed_rows.append(item)
                            next_map[sid] = item
                deleted_sids = []
                for sid in excluded:
                    if sid not in rows_by_sid and (sid in next_map or sid not in (prev_excluded or ())):
                        next_map.pop(sid, None)
                        deleted_sids.append(sid)
                if not changed_rows and not deleted_sids:
                    pass
                elif is_sqlite:
                    storage.upsert_observed_sessions_delta(
                        obs_path.parent, changed_rows, deleted=deleted_sids,
                    )
                    self._last_saved_observed_map = next_map
                    self._last_saved_observed_excluded = set(excluded)
                    self._last_observed_save_sig = (
                        'sqlite', str(obs_path.parent), effective_observed_db_signature(obs_path.parent),
                    )
                else:
                    observed_sessions.upsert(self.observed_sessions_path, list(rows_by_sid.values()), excluded=excluded)
                    self._last_saved_observed_map = rows_by_sid
                    self._last_saved_observed_excluded = set(excluded)
                    self._last_observed_save_sig = ('json', str(obs_path), file_signature(obs_path))
            else:
                observed_sessions.upsert(self.observed_sessions_path, list(rows_by_sid.values()), excluded=excluded)
                if is_sqlite:
                    post_sig = ('sqlite', str(obs_path.parent), effective_observed_db_signature(obs_path.parent))
                else:
                    post_sig = ('json', str(obs_path), file_signature(obs_path))
                self._last_saved_observed_map = rows_by_sid
                self._last_saved_observed_excluded = set(excluded)
                self._last_observed_save_sig = post_sig
            _save_observed_turn_sources(self, obs_path.parent, raw_rows)

        if pending_deletions:
            with self.lock:
                if isinstance(getattr(self, '_pending_observed_deletions', None), set):
                    self._pending_observed_deletions.difference_update(pending_deletions)

    def save_observed_sessions(self):
        from tatai.storage.wal_keeper import db_and_wal_signature, file_signature

        if not isinstance(self.sessions, _TrackedSessionsMap):
            return Board._save_observed_sessions_untracked(self, db_and_wal_signature, file_signature)

        with self.lock:
            obs_path = Path(self.observed_sessions_path)
            save_lock = getattr(self, '_observed_save_lock', None)
            if save_lock is None:
                save_lock = self._observed_save_lock = threading.Lock()
            is_cold = not getattr(self, '_observed_initialized', False)
            if is_cold:
                raw_rows, pending_deletions, excluded, dirty_sids = Board._save_observed_snapshot_locked(self)
            else:
                dirty_sids = self.sessions.drain_dirty_observed()
                pending_all = getattr(self, '_pending_observed_deletions', None)
                if isinstance(pending_all, set):
                    pending_deletions = set(pending_all)
                    pending_all.clear()
                else:
                    pending_deletions = set()
                pending_deletions.difference_update(self.sessions.keys())
                if not dirty_sids and not pending_deletions:
                    return
                dirty_raw_rows = {}
                absent_or_excluded = set()
                for sid in dirty_sids:
                    row = self.sessions.get(sid)
                    if (row is not None
                            and not row.get('_worktree_wait_placeholder')
                            and sid not in self.excluded_sessions):
                        dirty_raw_rows[sid] = dict(row)
                    else:
                        absent_or_excluded.add(sid)

        if is_cold:
            rows_by_sid = {}
            for row in raw_rows:
                try:
                    sanitized = observed_sessions.metadata(row)
                except ValueError:
                    continue
                rows_by_sid[sanitized['session_id']] = sanitized
            restore_sids = set(dirty_sids) | set(rows_by_sid.keys())
            try:
                with save_lock:
                    is_sqlite = obs_path.name == observed_sessions.STANDARD_FILENAME
                    observed_sessions.upsert(
                        self.observed_sessions_path, list(rows_by_sid.values()), excluded=excluded,
                    )
                    _save_observed_turn_sources(self, obs_path.parent, raw_rows)
                    if is_sqlite:
                        post_sig = ('sqlite', str(obs_path.parent), effective_observed_db_signature(obs_path.parent))
                    else:
                        post_sig = ('json', str(obs_path), file_signature(obs_path))
                    self._last_saved_observed_map = rows_by_sid
                    self._last_saved_observed_excluded = set(excluded)
                    self._last_observed_save_sig = post_sig
                    if is_sqlite:
                        self._observed_db_rev = observed_domain_revision(obs_path.parent)
                    self._observed_initialized = True
            except Exception:
                Board._restore_observed_dirty(self, restore_sids, pending_deletions)
                raise
            return

        dirty_rows = {}
        for sid, row in dirty_raw_rows.items():
            try:
                sanitized = observed_sessions.metadata(row)
            except ValueError:
                continue
            dirty_rows[sanitized['session_id']] = sanitized

        need_full_fallback = False
        try:
            with save_lock:
                is_sqlite = obs_path.name == observed_sessions.STANDARD_FILENAME
                if is_sqlite:
                    storage_sig = ('sqlite', str(obs_path.parent), effective_observed_db_signature(obs_path.parent))
                else:
                    storage_sig = ('json', str(obs_path), file_signature(obs_path))

                prev_map = getattr(self, '_last_saved_observed_map', None)
                prev_excluded = getattr(self, '_last_saved_observed_excluded', None)
                prev_sig = getattr(self, '_last_observed_save_sig', None)

                observed_rev = observed_domain_revision(obs_path.parent) if is_sqlite else None
                saved_rev = getattr(self, '_observed_db_rev', None)
                same_store = (is_sqlite and prev_sig and prev_sig[:2] == storage_sig[:2]
                              and prev_sig[2][0] and storage_sig[2][0]
                              and prev_sig[2][0][:2] == storage_sig[2][0][:2])
                domain_unchanged = (same_store and observed_rev == saved_rev if observed_rev is not None
                                    else saved_rev is None and prev_sig == storage_sig)
                if is_sqlite and prev_map is not None and domain_unchanged:
                    changed_rows = []
                    for sid, item in dirty_rows.items():
                        prev_item = prev_map.get(sid)
                        if prev_item is None:
                            changed_rows.append(item)
                        elif prev_item != item:
                            # Avoid out-of-order stale snapshots regressing a newer write.
                            if item.get('updated_at', 0) >= prev_item.get('updated_at', 0):
                                changed_rows.append(item)
                    deleted_ids = sorted(
                        (pending_deletions | {sid for sid in absent_or_excluded if sid in prev_map})
                        - dirty_rows.keys()
                    )
                    if changed_rows or deleted_ids:
                        result = storage.upsert_observed_sessions_delta(
                            obs_path.parent, changed_rows, deleted=deleted_ids,
                        )
                        prev_map.update((item['session_id'], item) for item in changed_rows)
                        for sid in deleted_ids:
                            prev_map.pop(sid, None)
                        self._last_saved_observed_excluded = (
                            (set(prev_excluded or ()) | set(deleted_ids)) - dirty_rows.keys()
                        )
                        if observed_rev is not None:
                            # Advance by this call's writes so a concurrent external write remains visible.
                            observed_rev += result['added'] + result['updated'] + result['deleted']
                    _save_observed_turn_sources(self, obs_path.parent, dirty_raw_rows.values())
                    self._last_observed_save_sig = ('sqlite', str(obs_path.parent), effective_observed_db_signature(obs_path.parent))
                    self._observed_db_rev = observed_rev
                else:
                    need_full_fallback = True
        except Exception:
            Board._restore_observed_dirty(self, dirty_sids, pending_deletions)
            raise

        if need_full_fallback:
            with self.lock:
                raw_rows, fb_pending, excluded, fb_dirty = Board._save_observed_snapshot_locked(self)
            combined_pending = pending_deletions | fb_pending
            combined_dirty = dirty_sids | fb_dirty
            excluded = excluded | combined_pending
            rows_by_sid = {}
            for row in raw_rows:
                try:
                    sanitized = observed_sessions.metadata(row)
                except ValueError:
                    continue
                rows_by_sid[sanitized['session_id']] = sanitized
            try:
                with save_lock:
                    is_sqlite = obs_path.name == observed_sessions.STANDARD_FILENAME
                    observed_sessions.upsert(
                        self.observed_sessions_path, list(rows_by_sid.values()), excluded=excluded,
                    )
                    _save_observed_turn_sources(self, obs_path.parent, raw_rows)
                    if is_sqlite:
                        post_sig = ('sqlite', str(obs_path.parent), effective_observed_db_signature(obs_path.parent))
                    else:
                        post_sig = ('json', str(obs_path), file_signature(obs_path))
                    self._last_saved_observed_map = rows_by_sid
                    self._last_saved_observed_excluded = set(excluded)
                    self._last_observed_save_sig = post_sig
                    if is_sqlite:
                        self._observed_db_rev = observed_domain_revision(obs_path.parent)
                    self._observed_initialized = True
            except Exception:
                Board._restore_observed_dirty(self, combined_dirty, combined_pending)
                raise

    def record_followup_request(self, session_id, request_id):
        """Persist accepted IDs before dispatch so retries cannot deliver twice."""
        now = time.time()
        with self.lock:
            self.followup_requests[f'{session_id}:{request_id}'] = now
            if len(self.followup_requests) > 2000:
                latest = sorted(self.followup_requests.items(), key=lambda pair: pair[1], reverse=True)[:1000]
                self.followup_requests = dict(latest)
            after_release = getattr(self.lock, 'after_release', None)
            if callable(after_release):
                after_release(_persist_followup_request, session_id, request_id, now)
        if not callable(after_release):
            _persist_followup_request(session_id, request_id, now)

    def save_created_threads(self):
        with self.lock:
            created = {
                sid: dict(task) for sid, task in self.sessions.items()
                if task.get('created_by_board') and not task.get('_worktree_wait_placeholder')
            }
            ct_lock = getattr(self, '_created_threads_save_lock', None)
            if ct_lock is None:
                ct_lock = self._created_threads_save_lock = threading.Lock()
        ct_dir, ct_extra = _state_target('created_threads', paths.CREATED_THREADS_FILE, _INITIAL_CREATED_THREADS_FILE)
        with ct_lock:
            storage.save_created_threads(ct_dir, created, extra_sources=ct_extra)
        persist_observed(self)

    def reconcile_created_team_thread(self, session_id, settlement, *, stale_only=False):
        """Settle the existing created-thread row without rebuilding other session records."""
        owns_lock = getattr(self.lock, '_is_owned', None)
        after_release = getattr(self.lock, 'after_release', None)
        if callable(after_release) and owns_lock and owns_lock():
            # The team orchestrator calls this while publishing its in-memory settlement.
            pending = vars(self).setdefault('_deferred_created_thread_settlements', {})
            previous = pending.get(session_id)
            if previous is None or previous[0]['updated_at'] <= settlement['updated_at']:
                pending[session_id] = (dict(settlement), stale_only)
                after_release(self.flush_deferred_created_thread_settlements)
            return True
        ct_dir, _ = _state_target('created_threads', paths.CREATED_THREADS_FILE, _INITIAL_CREATED_THREADS_FILE)
        if not storage.db_exists(ct_dir):
            return False
        with storage.open_db(ct_dir) as conn, storage.write_transaction(conn):
            row = conn.execute(
                'SELECT payload_json FROM created_threads WHERE session_id=?', (session_id,),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(row['payload_json'])
            if (payload.get('updated_at') or 0) > settlement['updated_at']:
                return False
            if stale_only and payload.get('status') != 'running' and not payload.get('status_pending'):
                return False
            payload.update(settlement)
            conn.execute(
                'UPDATE created_threads SET updated_at=?, payload_json=? WHERE session_id=?',
                (payload['updated_at'], json.dumps(payload, ensure_ascii=False, allow_nan=False), session_id),
            )
        return True

    def flush_deferred_created_thread_settlements(self):
        with self.lock:
            queue = vars(self).get('_deferred_created_thread_settlements', {})
            pending = list(queue.items())
        for sid, entry in pending:
            settlement, stale_only = entry
            try:
                self.reconcile_created_team_thread(sid, settlement, stale_only=stale_only)
            except (sqlite3.Error, OSError):
                _LOG.warning('Unable to settle created thread %s, will retry', sid, exc_info=True)
                continue
            with self.lock:
                if queue.get(sid) is entry:
                    queue.pop(sid)

    def mark_read(self, session_id):
        from tatai.core import teams
        from tatai.web.handlers.worktree import mark_conflict_guard_read

        with self.lock:
            task = self.sessions.get(session_id)
            if task is None:
                return False
            activity = _read_activity(task)
        target = teams.resolve_single_model_target(session_id)
        with self.lock:
            current = self.sessions.get(session_id)
            if current is not task or _read_activity(task) != activity:
                return current is not None
            _, view = single_model_task_view(self, task, single_targets={session_id: target})
            previous = self.read_markers.get(session_id, 0)

        seen_at = mark_conflict_guard_read(self, session_id, task=view)
        if seen_at is None:
            seen_at = view.get('last_activity_at') or view.get('updated_at') or 0
        seen_at = max(previous, seen_at)
        rm_dir, rm_extra = _state_target('read_markers', paths.READ_MARKERS_FILE, _INITIAL_READ_MARKERS_FILE)
        storage.save_read_marker(rm_dir, session_id, seen_at, extra_sources=rm_extra)

        with self.lock:
            self.read_markers[session_id] = max(self.read_markers.get(session_id, 0), seen_at)
            current = self.sessions.get(session_id)
            # A newly arrived reply must survive a read of the previous turn.
            cleared = bool(current is task and task.get('app_unread')
                           and _read_activity(task) == activity)
            if cleared:
                task['app_unread'] = False
        if cleared:
            persist_observed(self)
        self.bump_event_seq()
        return True

    def mark_viewed(self, session_id):
        return self.mark_viewed_detail(session_id) is not None

    def mark_viewed_detail(self, session_id, *, expected_stamp=None):
        from tatai.web.routes import project_session_viewed_target

        target = project_session_viewed_target(self, session_id)
        if target is None:
            return None
        with self.lock:
            old_viewed = self.viewed_markers.get(session_id, 0)
        activity_at = target['activity_at']
        stale = bool(expected_stamp and target['content_stamp']
                     and expected_stamp != target['content_stamp'])
        final_viewed = old_viewed
        if not stale and target['unread'] and activity_at > 0:
            persisted = storage.save_viewed_marker(paths.DATA_DIR, session_id, activity_at)
            with self.lock:
                previous = self.viewed_markers.get(session_id, 0)
                final_viewed = max(previous, persisted)
                changed = final_viewed > previous
                if changed:
                    self.viewed_markers[session_id] = final_viewed
            if changed:
                self.bump_event_seq()
        unread = target['unread'] if stale else bool(target['unread'] and activity_at > 0)
        return {'ok': True, 'stale': stale, 'unread': unread,
                'unread_viewed': bool(unread and activity_at > 0 and final_viewed >= activity_at),
                'viewed_at': final_viewed, 'activity_at': activity_at if unread else 0.0,
                'content_stamp': target['content_stamp']}

    def _save_viewed_activity(self, session_id, activity_at):
        if activity_at is None:
            return False
        with self.lock:
            if activity_at <= self.viewed_markers.get(session_id, 0):
                return True
        persisted = storage.save_viewed_marker(paths.DATA_DIR, session_id, activity_at)
        with self.lock:
            if persisted <= self.viewed_markers.get(session_id, 0):
                return True
            self.viewed_markers[session_id] = persisted
        self.bump_event_seq()
        return True

    def advance_read_marker(self, session_id, seen_at):
        """Monotonically advance the read marker from desktop host view state."""
        if not isinstance(seen_at, (int, float)) or isinstance(seen_at, bool) or seen_at <= 0:
            return False
        with self.lock:
            task = self.sessions.get(session_id)
            if task is None:
                return False
            activity = _read_activity(task)
            needs_write = seen_at > self.read_markers.get(session_id, 0)

        if needs_write:
            rm_dir, rm_extra = _state_target('read_markers', paths.READ_MARKERS_FILE, _INITIAL_READ_MARKERS_FILE)
            persisted = storage.save_read_marker(rm_dir, session_id, float(seen_at), extra_sources=rm_extra)
        with self.lock:
            prev = self.read_markers.get(session_id, 0)
            changed = needs_write and persisted > prev
            if changed:
                self.read_markers[session_id] = persisted
            current = self.sessions.get(session_id)
            cleared_unread = bool(current is task and task.get('app_unread')
                                  and _read_activity(task) == activity
                                  and seen_at >= (task.get('last_activity_at') or task.get('updated_at') or 0))
            if cleared_unread:
                task['app_unread'] = False
        if cleared_unread:
            persist_observed(self)
        if changed or cleared_unread:
            self.bump_event_seq()
        return changed or cleared_unread

    def set_archived(self, session_id, archived):
        """Hide a session in the board until newer activity brings it back."""
        notify = getattr(self, 'notify_todo_sink', None)
        owns_lock = getattr(self.lock, '_is_owned', None)
        if not archived and owns_lock and owns_lock():
            # Follow-up handlers clear the archive during admission under board.lock.
            # Publish visibility now and let the event watcher persist the removal.
            if session_id not in self.sessions:
                return False
            marks = vars(self).setdefault('archived_sessions', {})
            pending = vars(self).setdefault('_deferred_unarchives', {})
            pending[session_id] = max(marks.pop(session_id, 0), pending.get(session_id, 0), time.time())
            self.bump_event_seq()
            if callable(notify):
                notify('notify_session_archived', session_id, archived=False)
            return True
        with self.lock:
            if session_id not in self.sessions:
                return False
            archive_lock = vars(self).setdefault('_archive_save_lock', threading.Lock())
        with archive_lock:
            with self.lock:
                if session_id not in self.sessions:
                    return False
            archived_at = time.time() if archived else None
            ar_dir, ar_extra = _state_target('archived_sessions', paths.ARCHIVED_FILE, _INITIAL_ARCHIVED_FILE)
            storage.set_archived_session(ar_dir, session_id, archived_at, extra_sources=ar_extra)
            with self.lock:
                marks = vars(self).setdefault('archived_sessions', {})
                task = self.sessions.get(session_id)
                unarchived_at = vars(self).get('_deferred_unarchives', {}).get(session_id, 0)
                expired = archived and (archived_at <= unarchived_at
                                        or task is not None and not board_archived(task, archived_at))
                if archived and not expired:
                    marks[session_id] = archived_at
                else:
                    marks.pop(session_id, None)
                if callable(notify):
                    notify('notify_session_archived', session_id, archived=archived and not expired)
            if expired:
                _delete_expired_archive(session_id, archived_at)
        bump = getattr(self, 'bump_event_seq', None)
        if callable(bump):
            bump()
        return True

    def flush_deferred_unarchives(self):
        if not vars(self).get('_deferred_unarchives'):
            return
        archive_lock = vars(self).setdefault('_archive_save_lock', threading.Lock())
        if not archive_lock.acquire(blocking=False):
            return
        try:
            with self.lock:
                pending = dict(self._deferred_unarchives)
            if not pending:
                return
            directory, _ = _state_target('archived_sessions', paths.ARCHIVED_FILE, _INITIAL_ARCHIVED_FILE)
            for sid, cutoff in pending.items():
                try:
                    with storage.open_db(directory) as conn, storage.write_transaction(conn):
                        conn.execute('DELETE FROM archived_sessions WHERE session_id=? AND archived_at<=?', (sid, cutoff))
                except (sqlite3.Error, OSError):
                    _LOG.warning('Unable to clear expired archive for %s, will retry', sid, exc_info=True)
                    continue
                with self.lock:
                    if self._deferred_unarchives.get(sid) == cutoff:
                        self._deferred_unarchives.pop(sid)
        finally:
            archive_lock.release()

    def remove_session(self, sid, *, reason, source=None):
        return remove_session_row(
            self.sessions, sid, reason=reason, source=source,
            excluded=sid in getattr(self, 'excluded_sessions', ()),
        )

    def resolve_or_restore_session(self, session_id):
        """Resolve the memory cache, or atomically mount one persisted historical session."""
        with self.lock:
            existing = self.sessions.get(session_id)
            if existing is not None:
                return dict(existing)
            if (session_id in getattr(self, 'excluded_sessions', ())
                    or session_id in getattr(self, '_pending_observed_deletions', ())):
                return None
            obs_path = Path(getattr(self, 'observed_sessions_path', paths.DATA_DIR / observed_sessions.STANDARD_FILENAME))
        if not isinstance(session_id, str) or not observed_sessions.SESSION_RE.fullmatch(session_id):
            return None
        try:
            ct_dir, ct_extra = _state_target('created_threads', paths.CREATED_THREADS_FILE, _INITIAL_CREATED_THREADS_FILE)
            created_row = storage.load_created_thread(ct_dir, session_id, extra_sources=ct_extra, readonly=True)
            observed_row = observed_sessions.read_one(obs_path, session_id, restoring=True, readonly=True)
            if created_row is None and observed_row is None:
                return None
            if created_row is not None and observed_row is not None:
                created_ts = created_row.get('updated_at') or 0
                obs_ts = observed_row.get('updated_at') or 0
                primary, secondary = ((observed_row, created_row) if obs_ts >= created_ts
                                      else (created_row, observed_row))
                merged = dict(primary)
                for key, value in secondary.items():
                    if merged.get(key) in (None, '') and value not in (None, ''):
                        merged[key] = value
                source_table = 'created_threads+observed_sessions'
            else:
                merged = dict(created_row if created_row is not None else observed_row)
                source_table = 'created_threads' if created_row is not None else 'observed_sessions'
            for flag in ('created_by_board', 'is_team_root'):
                if any(row is not None and row.get(flag) is True for row in (created_row, observed_row)):
                    merged[flag] = True
            if observed_sessions.is_ignored_background_session(merged):
                return None
            provider = merged.get('provider') if merged.get('provider') in {'trae', 'claude', 'antigravity'} else 'codex'
            native_id = merged.get('native_session_id')
            for identifier in (session_id, native_id) if native_id and native_id != session_id else (session_id,):
                root = cli_continuations.root_for_child(identifier, provider)
                if root and root != session_id:
                    return None
            restored_row = observed_sessions.metadata(merged, restoring=True)
            fallback = {'codex': '未命名任务', 'claude': 'Claude 任务', 'antigravity': 'Antigravity 任务'}.get(restored_row['provider'])
            if fallback and restored_row.get('title'):
                restored_row['title'] = clean_automatic_title(restored_row['title']) or fallback
        except (storage.StorageError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
            _LOG.warning('session_restore_storage_error session_id=%s error=%s', session_id, exc, exc_info=True)
            raise SessionRestoreStorageError(str(exc)) from exc
        with self.lock:
            existing = self.sessions.get(session_id)
            if existing is not None:
                return dict(existing)
            if (session_id in getattr(self, 'excluded_sessions', ())
                    or session_id in getattr(self, '_pending_observed_deletions', ())):
                return None
            mounted = self.sessions.setdefault(session_id, restored_row)
            _LOG.warning('session_restored_to_memory session_id=%s source_table=%s provider=%s',
                         session_id, source_table, restored_row.get('provider') or 'codex')
            return dict(mounted)

    def record_rollout_event(self, session_id, event, when, turn_id=None, title=None, *, raw_prompt=None):
        from tatai.core import team_orchestrator
        from tatai.web.handlers import worktree

        prompt_text = raw_prompt if raw_prompt is not None else title
        completed_root = False
        ignored_removed = False
        repeated_completion = False
        expired_archive = None
        observe_prompt = False
        continuation_root = cli_continuations.root_for_child(session_id, 'codex')
        is_deploy_report = waiting_for_deploy = False
        waiting_for_watch = False
        watch_armed_at = None
        turn_kind = 'human'
        followup = {}
        team_active = team_orchestrator.is_team_run_active(session_id)
        if continuation_root is None and not team_active and event in {'task_started', 'task_complete', 'turn_aborted'}:
            with self.lock:
                task = dict(self.sessions.get(session_id) or {})
                followup = dict(self.followups.get(session_id) or {})
            if followup.get('status') in {'completed', 'failed', 'canceled'}:
                followup = {}
            same_turn = event != 'task_started' or bool(followup) or task.get('turn_id') == turn_id
            turn_kind = _single_model_turn_kind(self, session_id, followup, task if same_turn else None)
        if continuation_root is None and not team_active and event in {'task_complete', 'turn_aborted'}:
            worktree.settle_background_periodic_watch(
                self, session_id, has_error=event != 'task_complete',
                needs_human=_followup_needs_attention(followup),
            )
        if continuation_root is None and event == 'task_complete':
            watch_armed_at = schedule_store.session_watch_armed_at(session_id)
        if continuation_root is None and event in {'task_complete', 'turn_aborted'}:
            with self.lock:
                task = self.sessions.get(session_id)
                eligible = (session_id not in self.excluded_sessions and task
                            and (not task.get('turn_id') or task['turn_id'] == turn_id)
                            and when >= task.get('updated_at', 0))
                followup = dict(self.followups.get(session_id) or {}) if eligible else {}
            if eligible:
                is_deploy_report, waiting_for_deploy = _settle_worktree_deploy_report(
                    self, session_id, followup, completed=event == 'task_complete',
                )
        with self.lock:
            if session_id in self.excluded_sessions:
                return
            if continuation_root is not None:
                self.remove_session(session_id, reason='merged_cli_child', source='Board.record_rollout_event')
                return
            current = self.sessions.get(session_id)
            if event == 'task_started':
                if current is None:
                    self.sessions[session_id] = {'session_id': session_id, 'title': '未命名任务', 'created_at': when}
                    current = self.sessions[session_id]
                if when >= current.get('updated_at', 0):
                    if not team_orchestrator.is_team_run_active(session_id):
                        _start_single_model_activity(current, turn_kind)
                    current.pop('completed_at', None)
                    if not current.get('_active_background_turn_kind'):
                        current['last_activity_at'] = max(current.get('last_activity_at') or 0, when)
                    current.update(observed_by_board=True, status_pending=False, status='running', turn_id=turn_id,
                                   updated_at=when, last_event=event, prompt_at=when)
                    _clear_settled_followup(self, session_id)
                    expired_archive = _clear_expired_archive_locked(self, session_id, current)
            elif event == 'user_message' and current is not None:
                if title and observed_sessions.is_ignored_background_session(current, title=title, prompt=prompt_text):
                    self.excluded_sessions.add(session_id)
                    self.remove_session(session_id, reason='ignored_background_session', source='Board.record_rollout_event')
                    self.followups.pop(session_id, None)
                    ignored_removed = True
                else:
                    if title and current.get('title') in {'未命名任务', 'Untitled task'}:
                        current['title'] = title
                    if when >= current.get('updated_at', 0):
                        observe_prompt = True
                        _clear_settled_followup(self, session_id)
            elif event in {'task_complete', 'turn_aborted'} and current is not None:
                if (not current.get('turn_id') or current['turn_id'] == turn_id) and when >= current.get('updated_at', 0):
                    if team_orchestrator.is_team_run_active(session_id):
                        current.update(observed_by_board=True, worker_status='completed', updated_at=when, last_event=event)
                        if not current.get('_active_background_turn_kind'):
                            current['last_activity_at'] = max(current.get('last_activity_at') or 0, when)
                    else:
                        was_running = current.get('status') == 'running'
                        repeated_completion = event == 'task_complete' and (
                            current.get('last_event') == event
                            or (not was_running and turn_id and current.get('completed_at')
                                and worktree.is_background_turn_trigger(current.get('last_turn_trigger_kind')))
                        )
                        silent_watch = not repeated_completion and worktree.silent_background_watch_handoff(
                            current, is_background_turn=worktree.is_background_turn_trigger(turn_kind),
                            watch_armed_at=watch_armed_at,
                            has_error=event != 'task_complete' or bool(current.get('last_error')),
                            needs_human=_followup_needs_attention(followup),
                        )
                        waiting_for_watch = (
                            watch_armed_at is not None and not current.get('last_error')
                            and worktree.watch_handoff_suppressed(current, watch_armed_at=watch_armed_at)
                        )
                        current.update(observed_by_board=True, status_pending=False, status='completed',
                                       updated_at=when, completed_at=when, last_event=event)
                        if not repeated_completion:
                            current['last_turn_trigger_kind'] = turn_kind
                        if waiting_for_deploy or is_deploy_report:
                            current['last_activity_at'] = max(current.get('last_activity_at') or 0, when)
                            current['app_unread'] = is_deploy_report and event == 'task_complete'
                        elif silent_watch:
                            _restore_background_activity(current, self.read_markers.get(session_id, 0))
                        elif not repeated_completion:
                            current['last_activity_at'] = max(current.get('last_activity_at') or 0, when)
                            if event == 'task_complete' and was_running:
                                current['app_unread'] = True
                        if not repeated_completion:
                            _clear_background_activity(current)
                        expired_archive = _clear_expired_archive_locked(self, session_id, current)
                        completed_root = session_id in pending_cli_followups(self)

        if observe_prompt:
            from tatai.web.handlers.worktree import observe_conflict_guard_user_prompt, observe_deploy_user_prompt
            observe_conflict_guard_user_prompt(self, session_id, prompt_text, when)
            observe_deploy_user_prompt(self, session_id, prompt_text, when)
        if expired_archive is not None:
            _delete_expired_archive(session_id, expired_archive)
        persist_observed(self)
        if ignored_removed:
            return
        if event in {'task_complete', 'turn_aborted'}:
            if not is_deploy_report:
                wake_worktree_waiters(self)
            if not (waiting_for_deploy or waiting_for_watch or repeated_completion) and not team_orchestrator.is_team_run_active(session_id):
                _notify_feishu(self)
        if completed_root:
            threading.Thread(target=dispatch_ready_cli_followups, args=(self,), daemon=True).start()
        if event in {'task_complete', 'turn_aborted'} and not waiting_for_deploy:
            delivery_busy_fn = getattr(worktree, 'worktree_delivery_busy', None)
            if not (callable(delivery_busy_fn) and delivery_busy_fn(self, session_id)):
                self.notify_scheduler_session_idle(session_id)

    def update_followup(self, session_id, **values):
        from tatai.core import team_orchestrator
        from tatai.web.handlers import worktree

        cli_request_id = values.pop('_cli_request_id', None)
        if cli_request_id:
            with self.lock:
                if (self.followups.get(session_id) or {}).get('client_request_id') != cli_request_id:
                    return
        stats_provider = None
        stats_native_hint = None
        stats_path = None
        expired_archive = None
        restatement_turn = None
        cleaned_model = None
        dispatch_queued_next = False
        preserve_task_status = bool(values.pop('_preserve_task_status', False))
        completed = values.get('status') == 'completed'
        status = values.get('status')
        turn_kind = 'human'
        if not preserve_task_status and status in {'running', 'completed', 'failed'}:
            with self.lock:
                followup = dict(self.followups.get(session_id) or {})
                task = dict(self.sessions.get(session_id) or {})
            turn_kind = _single_model_turn_kind(self, session_id, {**followup, **values}, task)
        is_background_turn = worktree.is_background_turn_trigger(turn_kind)
        waiting_for_watch = False
        watch_armed_at = None
        if completed and not preserve_task_status and not (values.get('error') or values.get('stopped')):
            watch_armed_at = schedule_store.session_watch_armed_at(session_id)
        if 'model' in values:
            cleaned_model = observed_sessions.clean_model_name(values.pop('model'))
            if cleaned_model:
                values['model'] = cleaned_model
        if values.get('status') == 'failed' and values.get('error') and not values.get('stopped'):
            values['error'] = _friendly_turn_error(values['error'])
        is_deploy_report = waiting_for_deploy = False
        if values.get('status') in {'completed', 'failed'} and not preserve_task_status:
            with self.lock:
                pending_followup = dict(self.followups.get(session_id) or {})
            if pending_followup:
                is_deploy_report, waiting_for_deploy = _settle_worktree_deploy_report(
                    self, session_id, pending_followup,
                    completed=values['status'] == 'completed' and not values.get('stopped'),
                )
        if values.get('status') in {'completed', 'failed'} and not preserve_task_status:
            worktree.settle_background_periodic_watch(
                self, session_id, request_id=cli_request_id,
                has_error=bool(values.get('error') or values.get('stopped') or values.get('status') == 'failed'),
                needs_human=_followup_needs_attention(values),
            )
        with self.lock:
            state = self.followups.get(session_id)
            if state is None or (cli_request_id and state.get('client_request_id') != cli_request_id):
                return
            repeated_completion = completed and state.get('status') == 'completed'
            state.update(values)
            state['updated_at'] = time.time()
            mark_event_dirty = getattr(self, 'mark_event_dirty', None)
            if mark_event_dirty is not None:
                mark_event_dirty(session_id)
            task = self.sessions.get(session_id)
            if task and cleaned_model:
                task['model'] = cleaned_model
            if task and values.get('status') == 'running':
                now = time.time()
                submitted_at = state.get('submitted_at')
                prompt_ts = submitted_at if isinstance(submitted_at, (int, float)) else now
                prev_prompt = task.get('prompt_at')
                next_prompt = max(prev_prompt, prompt_ts) if isinstance(prev_prompt, (int, float)) else prompt_ts
                if not preserve_task_status and not team_orchestrator.is_team_run_active(session_id):
                    _start_single_model_activity(task, turn_kind)
                if not task.get('_active_background_turn_kind'):
                    task['last_activity_at'] = now
                task.update(observed_by_board=True, status_pending=False, status='running',
                            updated_at=now, last_event='browser_followup', prompt_at=next_prompt)
                task.pop('completed_at', None)
                task.pop('last_error', None)
                expired_archive = _clear_expired_archive_locked(self, session_id, task)
                if values.get('turn_id'):
                    task['turn_id'] = values['turn_id']
                    if state.get('confirmation_stage') == 'restating':
                        restatement_turn = values['turn_id']
            elif task and values.get('status') in {'completed', 'failed'}:
                team_root_busy = team_orchestrator.is_team_run_active(session_id)
                now = time.time()
                if preserve_task_status:
                    pass
                elif team_root_busy:
                    task.update(
                        observed_by_board=True,
                        worker_status=values.get('status'),
                        updated_at=now,
                    )
                    if not task.get('_active_background_turn_kind'):
                        task['last_activity_at'] = now
                else:
                    submitted_at = state.get('submitted_at')
                    if isinstance(submitted_at, (int, float)) and submitted_at > (task.get('prompt_at') or 0):
                        task['prompt_at'] = submitted_at
                    waiting_for_watch = (
                        watch_armed_at is not None
                        and worktree.watch_handoff_suppressed(task, watch_armed_at=watch_armed_at, turn_started_at=submitted_at)
                    )
                    repeated_completion |= bool(
                        completed and is_background_turn and not task.get('_active_background_turn_kind')
                        and task.get('last_turn_trigger_kind') == turn_kind and task.get('status') == 'completed'
                        and task.get('last_event') in {'task_complete', 'Stop', 'host_idle_verified', 'browser_followup'}
                        and (submitted_at or 0) <= (task.get('completed_at') or task.get('updated_at') or 0)
                    )
                    silent_watch = completed and not repeated_completion and worktree.silent_background_watch_handoff(
                        task, is_background_turn=is_background_turn, watch_armed_at=watch_armed_at,
                        turn_started_at=submitted_at,
                        has_error=bool(values.get('error') or values.get('stopped') or task.get('last_error')),
                        needs_human=_followup_needs_attention(state),
                    ) and not waiting_for_deploy
                    started = task.pop('turn_started_at', None)
                    # A host Stop can be followed by a second completion from the same board request.
                    if not repeated_completion and not (completed and not values.get('error')
                            and task.get('provider') == 'antigravity' and task.get('status') == 'completed'
                            and task.get('completed_at')
                            and (state.get('submitted_at') or 0) <= task['completed_at']):
                        task.update(updated_at=now, completed_at=now, last_event='browser_followup')
                        if not silent_watch:
                            task['last_activity_at'] = now
                    task.update(observed_by_board=True, status_pending=False, status='completed')
                    if silent_watch:
                        _restore_background_activity(task, self.read_markers.get(session_id, 0))
                    elif not repeated_completion or waiting_for_deploy:
                        task['app_unread'] = not waiting_for_deploy and (
                            completed or bool(values.get('error') and not values.get('stopped'))
                        )
                    if not repeated_completion:
                        task['last_turn_trigger_kind'] = turn_kind
                    if not repeated_completion:
                        _clear_background_activity(task)
                    expired_archive = _clear_expired_archive_locked(self, session_id, task)
                    if isinstance(started, (int, float)):
                        task['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                    if values.get('status') == 'failed' and values.get('error') and not values.get('stopped'):
                        task['last_error'] = values['error'][:300]
                    elif values.get('status') == 'completed':
                        task.pop('last_error', None)
                if not preserve_task_status:
                    stats_provider = task.get('provider')
                    stats_native_hint = task.get('native_session_id')
                    if not team_root_busy and (values.get('status') == 'completed' or values.get('stopped')) and has_queued_followups(self, session_id):
                        dispatch_queued_next = True
            confirmation_stage = state.get('confirmation_stage')
            outbox_req_id = state.get('client_request_id')
            try:
                if values.get('status') in {'completed', 'failed'} or values.get('stopped'):
                    cli_restart_resume.clear_inflight_cli_turn(self, session_id, request_id=outbox_req_id)
                elif cli_request_id and values.get('turn_id'):
                    cli_restart_resume.update_inflight_cli_turn_id(self, session_id, cli_request_id, values['turn_id'])
            except (OSError, sqlite3.Error):
                _LOG.exception('Unable to update CLI restart checkpoint')
            outbox_status = state.get('status')
            outbox_stopped = bool(state.get('stopped'))
            outbox_error = state.get('error')
            bridge_obj = state.get('bridge')
            stop_pending = bool(
                (getattr(bridge_obj, 'stop_requested', None) and bridge_obj.stop_requested.is_set())
                or (getattr(bridge_obj, 'interrupt_requested', None) and bridge_obj.interrupt_requested.is_set())
            )
        if expired_archive is not None:
            _delete_expired_archive(session_id, expired_archive)
        if restatement_turn:
            bind_board_turn(session_id, restatement_turn)
        if stats_provider in {'claude', 'antigravity'}:
            try:
                active_native = cli_continuations.active_native_id(session_id, stats_native_hint)
            except (sqlite3.Error, OSError):
                active_native = stats_native_hint
            if active_native:
                host_sessions = claude_sessions if stats_provider == 'claude' else antigravity_sessions
                stats_path = host_sessions.find_transcript(active_native)
        if outbox_req_id and not (stop_pending and outbox_status in {'starting', 'running'}):
            try:
                followup_outbox.sync_from_followup(
                    session_id,
                    outbox_req_id,
                    status=outbox_status,
                    stopped=outbox_stopped,
                    error=outbox_error,
                )
            except (sqlite3.Error, OSError):
                pass
        if stats_path:
            stats_mod = claude_sessions if stats_provider == 'claude' else antigravity_sessions
            stats = dict(stats_mod.turn_stats(stats_path))
            detail_fn = getattr(stats_mod, 'turn_metrics_summary', None)
            detail = dict(detail_fn(stats_path)) if callable(detail_fn) else {}
            if 'model' in stats:
                cleaned_stat_model = observed_sessions.clean_model_name(stats.pop('model'))
                if cleaned_stat_model:
                    stats['model'] = cleaned_stat_model
            ctx_tokens = detail.get('context_tokens')
            ctx_limit = detail.get('context_limit')
            if isinstance(ctx_tokens, int) and not isinstance(ctx_tokens, bool) and ctx_tokens > 0:
                stats['context_tokens'] = ctx_tokens
                if isinstance(ctx_limit, int) and not isinstance(ctx_limit, bool) and ctx_limit > 0:
                    stats['context_limit'] = ctx_limit
            compactions = detail.get('compaction_count')
            if isinstance(compactions, int) and not isinstance(compactions, bool) and compactions > 0:
                stats['compaction_count'] = compactions
                if detail.get('last_compaction_at') is not None:
                    stats['last_compaction_at'] = detail['last_compaction_at']
                if 'context_limit' not in stats and isinstance(ctx_limit, int) and not isinstance(ctx_limit, bool) and ctx_limit > 0:
                    stats['context_limit'] = ctx_limit
            if stats:
                with self.lock:
                    task = self.sessions.get(session_id)
                    if task is not None:
                        task.update(stats)
        if values.get('status') == 'completed':
            if confirmation_stage == 'restating':
                pending_now = pending_board_request(session_id) or {}
                awaiting = True if pending_now.get('phase') == 'awaiting' else finish_board_restatement(session_id)
                prompt = editable_prompt((pending_board_request(session_id) or {}).get('prompt')) if awaiting else None
                with self.lock:
                    state = self.followups.get(session_id)
                    if state:
                        state['confirmation_pending'] = awaiting
                        state['original_prompt'] = prompt
            elif confirmation_stage == 'executing':
                finish_board_execution(session_id)
        elif values.get('status') == 'failed' and confirmation_stage in {'restating', 'executing'}:
            try:
                cancel_board_request(session_id)
            except (sqlite3.Error, OSError):
                pass

        persist_observed(self)
        from tatai.core import teams
        root_sid = teams.root_for_worker_session(session_id)
        if root_sid and teams.resolve_single_model_target(root_sid) == session_id:
            self.bump_event_seq()
        if values.get('status') in {'completed', 'failed'} and not preserve_task_status:
            if not is_deploy_report:
                wake_worktree_waiters(self)
            if not (waiting_for_deploy or waiting_for_watch or repeated_completion) and not team_orchestrator.is_team_run_active(session_id):
                _notify_feishu(self)
        if dispatch_queued_next:
            threading.Thread(target=dispatch_ready_cli_followups, args=(self,), daemon=True).start()
        if status in {'completed', 'failed', 'canceled'} and not waiting_for_deploy:
            delivery_busy_fn = getattr(worktree, 'worktree_delivery_busy', None)
            if not (callable(delivery_busy_fn) and delivery_busy_fn(self, session_id)):
                self.notify_scheduler_session_idle(session_id)

    def available_models(self):
        with self.lock:
            cached = self.models.copy()
            fresh = bool(cached) and (time.time() - self.models_updated_at < 300)
        if fresh:
            return cached
        result = query_app_server([('model/list', {'limit': 100, 'includeHidden': False})])[0]
        models = []
        for item in result.get('data', []):
            model_id = item.get('id')
            efforts = [value.get('reasoningEffort') for value in item.get('supportedReasoningEfforts', [])]
            if isinstance(model_id, str) and model_id and (not item.get('hidden')):
                models.append({'id': model_id, 'name': item.get('displayName') or model_id, 'efforts': [x for x in efforts if isinstance(x, str)], 'default_effort': item.get('defaultReasoningEffort')})
        existing_ids = {m['id'] for m in models}
        models.extend(aiden_gateway_models(existing_ids=existing_ids))
        with self.lock:
            if models:
                self.models = models
                self.models_updated_at = time.time()
            return self.models.copy()

    def available_codex_channels(self):
        try:
            return app_server_bridge.codex_configured_channels()
        except Exception:
            return {'profiles': [], 'providers': []}

    def available_usage_limits(self):
        """Read the Codex account's quota windows, cached to avoid frequent CLI calls."""
        with self.usage_lock:
            if self.usage_limits is not None and time.time() - self.usage_updated_at < 60:
                return self.usage_limits.copy()
            result = query_app_server([('account/rateLimits/read', {})])[0]
            if 'error' in result:
                raise RuntimeError(result['error'])
            buckets = result.get('rateLimitsByLimitId') or {}
            core = buckets.get('codex') or result.get('rateLimits') or {}
            windows = []
            for key in ('primary', 'secondary'):
                item = core.get(key) or {}
                used = item.get('usedPercent')
                duration = item.get('windowDurationMins')
                if isinstance(used, (int, float)) and isinstance(duration, (int, float)) and (duration > 0):
                    windows.append({'windowDurationMins': duration, 'remainingPercent': max(0, min(100, 100 - used)), 'resetsAt': item.get('resetsAt')})
            self.usage_limits = {'windows': windows, 'updatedAt': time.time()}
            self.usage_updated_at = time.time()
            return self.usage_limits.copy()

    def available_aiden_usage_limits(self, force=False):
        """Read the Aiden Gateway gemini-4-neon 24h quota window, with a short cache."""
        with self.aiden_usage_lock:
            now = time.time()
            if not force and self.aiden_usage_limits is not None:
                ttl = 45 if self.aiden_usage_limits.get('windows') else 15
                if now - self.aiden_usage_updated_at < ttl:
                    return self.aiden_usage_limits.copy()
            data = aiden_model_usage_limits(force=bool(force))
            if data.get('windows') or self.aiden_usage_limits is None or force or not data.get('installed'):
                self.aiden_usage_limits = data
            self.aiden_usage_updated_at = time.time()
            return self.aiden_usage_limits.copy()

    # ----- remote relay connector lifecycle -----------------------------------------------------------------

    def _init_event_tracking(self):
        self.event_wake = threading.Event()
        self._event_stop = threading.Event()
        self._event_dirty_lock = threading.Lock()
        self._event_signature_lock = threading.Lock()
        self._event_dirty_sids = set()
        self._event_hot_sids = set()
        self._event_full_dirty = True
        self._event_revision = 0
        self.sessions._event_observer = self.mark_event_dirty
        for name in _EVENT_SESSION_MAPS:
            value = getattr(self, name, None)
            mark = self.mark_session_hot if name == 'followups' else self.mark_event_dirty
            setattr(self, name, _EventSessionMap(value or {}, mark))

    def mark_event_dirty(self, sid=None):
        """Record a session change or an explicit full invalidation and wake the watcher."""
        with self._event_dirty_lock:
            if sid is None:
                self._event_full_dirty = True
            else:
                self._event_dirty_sids.add(sid)
            self._event_revision += 1
        self.event_wake.set()

    def mark_session_hot(self, sid):
        """Keep a session eligible for immediate transcript probes after an explicit touch."""
        if sid is None:
            self.mark_event_dirty()
            return
        with self._event_dirty_lock:
            self._event_hot_sids.add(sid)
            self._event_dirty_sids.add(sid)
            self._event_revision += 1
        self.event_wake.set()

    def _take_event_changes(self):
        with self._event_dirty_lock:
            changes = (self._event_dirty_sids, self._event_hot_sids, self._event_full_dirty, self._event_revision)
            self._event_dirty_sids = set()
            self._event_hot_sids = set()
            self._event_full_dirty = False
        return changes

    def register_event_listener(self, callback):
        """Coalesced notifications run on a daemon, never on a board mutation thread."""
        with self.events:
            listeners = vars(self).setdefault('_event_listeners', set())
            listeners.add(callback)
            thread = getattr(self, '_event_listener_thread', None)
            if thread is None or not thread.is_alive():
                self._event_listener_pending = False
                self._event_listener_sids = set()
                self._event_listener_all = False
                self._event_listener_thread = threading.Thread(target=self._dispatch_event_listeners,
                                                               name='board-event-listeners', daemon=True)
                self._event_listener_thread.start()

    def unregister_event_listener(self, callback):
        with self.events:
            getattr(self, '_event_listeners', set()).discard(callback)
            self.events.notify_all()

    def _dispatch_event_listeners(self):
        while True:
            with self.events:
                while self._event_listeners and not self._event_listener_pending:
                    self.events.wait()
                if not self._event_listeners:
                    self._event_listener_thread = None
                    return
                listeners = tuple(self._event_listeners)
                changed = None if self._event_listener_all else frozenset(self._event_listener_sids)
                self._event_listener_pending = False
                self._event_listener_all = False
                self._event_listener_sids.clear()
            for callback in listeners:
                try:
                    callback(changed)
                except Exception:
                    _LOG.exception('board event listener failed')

    def bump_event_seq(self, sid=None, *, sids=None, changed_sids=None, wake_watcher=True):
        """Publish a change to SSE and optionally invalidate the signature watcher."""
        if changed_sids is not None:
            sids = changed_sids
        raw_sids = (frozenset(sids) if sids is not None else None) or (frozenset({sid}) if sid else None)
        if raw_sids is not None:
            expanded = set(raw_sids)
            try:
                from tatai.core import teams
                for changed_sid in raw_sids:
                    root_sid = teams.root_for_worker_session(changed_sid)
                    if root_sid:
                        expanded.add(root_sid)
            except Exception:
                pass
            scope_sids = frozenset(expanded)
        else:
            scope_sids = None
        wake = getattr(self, 'event_wake', None) if wake_watcher else None
        if wake is not None and scope_sids is not None:
            for changed_sid in scope_sids:
                self.mark_event_dirty(changed_sid)
        with self.events:
            log = getattr(self, '_event_change_log', None)
            if log is None:
                log = self._event_change_log = deque(maxlen=128)
            self.event_seq += 1
            log.append((self.event_seq, scope_sids))
            if getattr(self, '_event_listeners', None):
                self._event_listener_pending = True
                if scope_sids is None:
                    self._event_listener_all = True
                else:
                    self._event_listener_sids.update(scope_sids)
            self.events.notify_all()
        if wake is not None and scope_sids is None:
            wake.set()

    def event_changes_since(self, prev_seq, current_seq):
        """Return a precise scope only when the entire requested interval is known."""
        unknown = ('all', ())
        with self.events:
            if not prev_seq < current_seq <= self.event_seq:
                return unknown
            expected = prev_seq + 1
            changed = set()
            for seq, sids in getattr(self, '_event_change_log', ()):
                if seq <= prev_seq:
                    continue
                if seq != expected or sids is None:
                    return unknown
                changed.update(sids)
                if len(changed) > 32:
                    return unknown
                if seq == current_seq:
                    return ('sids', tuple(sorted(changed)))
                expected += 1
        return unknown

    def _on_relay_event(self, kind, data):
        """Connector-thread callback: non-blocking notification to wake SSE clients."""
        self.bump_event_seq()

    def set_relay_runtime_options(self, **options):
        """Configure non-persisted runtime overrides (used by tests for loopback/CA/fast backoff)."""
        allowed = {'allow_insecure_loopback', 'ssl_context', 'reconnect', 'forward_timeouts',
                   'last_seen_interval', 'use_system_proxy'}
        unknown = set(options) - allowed
        if unknown:
            raise ValueError('unknown relay runtime options: %s' % ', '.join(sorted(unknown)))
        with self._relay_lock:
            self._relay_runtime_options.update(options)

    def _allow_insecure_loopback(self):
        return bool(self._relay_runtime_options.get('allow_insecure_loopback', False))

    def relay_settings(self):
        """Read and validate current persisted remote settings (without mutating disk)."""
        return load_remote_settings(paths.DATA_DIR, allow_insecure_loopback=self._allow_insecure_loopback())

    def share_store(self):
        """Thread-safe single-session share store shared across AuthManager, HTTP handlers, and RelayService."""
        from tatai.remote.share_store import ShareStore
        with self._relay_lock:
            target_dir = Path(paths.DATA_DIR)
            if self._share_store is None or self._share_store_dir != target_dir:
                self._share_store = ShareStore(target_dir).load()
                self._share_store_dir = target_dir
            return self._share_store

    def relay_service(self):
        with self._relay_lock:
            return self._relay_service

    def _build_relay_service(self, settings):
        from tatai.remote.service import RelayConfig, RelayService
        addr = getattr(self, 'server_address', None)
        local_host = addr[0] if isinstance(addr, tuple) and addr and addr[0] else paths.HOST
        opts = dict(self._relay_runtime_options)
        config = RelayConfig(
            data_dir=paths.DATA_DIR,
            enabled=bool(settings['enabled']),
            relay_url=settings['relay_url'],
            local_host=local_host,
            local_port=self.server_port,
            connector_token=self.connector_token,
            allow_folder_browse=bool(settings['allow_folder_browse']),
            allow_global_settings=bool(settings['allow_global_settings']),
            confirmation_timeout=int(settings['confirmation_timeout']),
            agent_name=settings['agent_name'],
            custom_slug=settings.get('custom_slug', ''),
            access_pin=settings.get('access_pin', ''),
            legacy_forwarding_headers=False,
            allow_insecure_loopback=bool(opts.get('allow_insecure_loopback', False)),
            use_system_proxy=bool(opts.get('use_system_proxy', False)),
            forward_timeouts=opts.get('forward_timeouts'),
            reconnect=opts.get('reconnect'),
            ssl_context=opts.get('ssl_context'),
            last_seen_interval=opts.get('last_seen_interval', 300.0),
        )
        try:
            shares = self.share_store()
        except RemoteStorageError:
            shares = None
        return RelayService(config, listener=self._on_relay_event, share_store=shares, local_server=self)

    def configure_relay(self, settings=None, *, persist=False, **runtime_options):
        """Apply new remote settings; hot-update capabilities when only switches changed, otherwise restart."""
        if runtime_options:
            self.set_relay_runtime_options(**runtime_options)
        with self._relay_lock:
            allow_insecure = self._allow_insecure_loopback()
            old_settings = dict(self._relay_settings) if self._relay_settings is not None else None
            if old_settings is None:
                try:
                    old_settings = load_remote_settings(paths.DATA_DIR, allow_insecure_loopback=allow_insecure)
                except (RemoteStorageError, ValueError):
                    old_settings = default_remote_settings()
            if settings is None:
                new_settings = load_remote_settings(paths.DATA_DIR, allow_insecure_loopback=allow_insecure)
            else:
                new_settings = validate_remote_settings(
                    settings,
                    allow_insecure_loopback=allow_insecure,
                    base=old_settings,
                )
                if persist:
                    new_settings = save_remote_settings(
                        new_settings,
                        paths.DATA_DIR,
                        allow_insecure_loopback=allow_insecure,
                    )
            self._relay_settings_error = None
            service = self._relay_service
            restart_unchanged = all(new_settings[k] == old_settings.get(k) for k in REMOTE_RESTART_KEYS)
            if service is not None and service.running and restart_unchanged and not runtime_options:
                service.set_capabilities(
                    allow_folder_browse=new_settings['allow_folder_browse'],
                    allow_global_settings=new_settings['allow_global_settings'],
                )
                self._relay_settings = dict(new_settings)
                self.bump_event_seq()
                return True
            if service is not None:
                service.stop()
                self._relay_service = None
            old_pin = old_settings.get('access_pin') or ''
            old_slug = old_settings.get('custom_slug') or ''
            pin_changed = bool(old_pin) and new_settings.get('access_pin', '') != old_pin
            slug_changed = bool(old_slug) and new_settings.get('custom_slug', '') != old_slug
            if pin_changed or slug_changed:
                try:
                    from tatai.remote.device_store import PersistentDeviceRegistry
                    PersistentDeviceRegistry(paths.DATA_DIR).load().clear()
                except Exception:
                    pass
            self._relay_settings = dict(new_settings)
            new_service = self._build_relay_service(new_settings)
            self._relay_service = new_service
            started = new_service.start()
            try:
                fsvc = self.feishu_service()
                if fsvc is not None and hasattr(fsvc, 'sync_remote_identity'):
                    fsvc.sync_remote_identity()
            except Exception:
                pass
            self.bump_event_seq()
            return started

    def start_relay(self):
        """Start the relay connector according to remote-settings.json (non-blocking; no network when disabled)."""
        with self._relay_lock:
            allow_insecure = self._allow_insecure_loopback()
            try:
                settings = load_remote_settings(paths.DATA_DIR, allow_insecure_loopback=allow_insecure)
            except RemoteStorageError as exc:
                if self._relay_service is not None:
                    self._relay_service.stop()
                    self._relay_service = None
                self._relay_settings = None
                self._relay_settings_error = ('storage', str(exc), time.time())
                return False
            except ValueError as exc:
                if self._relay_service is not None:
                    self._relay_service.stop()
                    self._relay_service = None
                self._relay_settings = None
                self._relay_settings_error = ('config', str(exc), time.time())
                return False
            self._relay_settings_error = None
            if self._relay_service is not None and self._relay_service.running:
                return True
            if self._relay_service is not None:
                self._relay_service.stop()
                self._relay_service = None
            self._relay_settings = dict(settings)
            service = self._build_relay_service(settings)
            self._relay_service = service
            return service.start()

    def stop_relay(self):
        """Stop the relay connector cleanly and flush persisted device last_seen timestamps."""
        with self._relay_lock:
            service = self._relay_service
            if service is not None:
                service.stop()

    def remote_status(self):
        """Detailed remote-access status snapshot for GET /api/remote/status."""
        from tatai.remote.backend import available as crypto_available
        from tatai.remote.device_store import DEVICES_FILE, PersistentDeviceRegistry
        from tatai.remote.errors import CryptoUnavailable
        from tatai.remote.link import WEBSOCKETS_MISSING, websockets_available
        from tatai.remote.storage import relay_directory

        has_crypto = crypto_available()
        has_ws = websockets_available()
        with self._relay_lock:
            service = self._relay_service
            settings = dict(self._relay_settings) if self._relay_settings is not None else None
            settings_error = self._relay_settings_error
            allow_insecure = self._allow_insecure_loopback()

        if settings is None and settings_error is None:
            try:
                settings = load_remote_settings(paths.DATA_DIR, allow_insecure_loopback=allow_insecure)
            except RemoteStorageError as exc:
                settings_error = ('storage', str(exc), time.time())
            except ValueError as exc:
                settings_error = ('config', str(exc), time.time())
        if settings is None:
            settings = default_remote_settings()

        if service is not None:
            snap = service.status()
        else:
            snap = {
                'state': 'disabled',
                'reason': None,
                'message': None,
                'since': self.booted_at,
                'retry_at': None,
                'online_since': None,
                'last_error': None,
                'relay_limits': None,
                'connects': 0,
                'failures': 0,
                'quota_exceeded_at': None,
                'enabled': bool(settings['enabled']),
                'relay_url': None,
                'agent_id': None,
                'devices': 0,
                'sessions': 0,
                'pending_pairings': 0,
                'registry_error': None,
                'capabilities': {
                    remote_routes.FOLDER_BROWSE: bool(settings['allow_folder_browse']),
                    remote_routes.GLOBAL_SETTINGS: bool(settings['allow_global_settings']),
                },
            }

        if settings_error is not None:
            err_reason, err_msg, err_at = settings_error
            snap['state'] = 'error'
            snap['reason'] = err_reason
            snap['message'] = err_msg
            snap['last_error'] = {'reason': err_reason, 'message': err_msg, 'at': err_at}
        elif not has_crypto or not has_ws:
            if snap.get('state') in ('disabled', 'stopped', 'unavailable'):
                snap['state'] = 'unavailable'
                snap['reason'] = 'dependency'
                snap['message'] = str(CryptoUnavailable()) if not has_crypto else WEBSOCKETS_MISSING

        if service is None or service._registry is None:
            devices_path = os.path.join(relay_directory(paths.DATA_DIR), DEVICES_FILE)
            if os.path.lexists(devices_path):
                try:
                    snap['devices'] = PersistentDeviceRegistry(paths.DATA_DIR).load().count()
                except RemoteStorageError as exc:
                    snap['registry_error'] = str(exc)

        agent_url = snap.get('relay_url')
        snap['enabled'] = bool(settings['enabled'])
        snap['relay_url'] = settings['relay_url']
        snap['agent_url'] = agent_url
        snap['crypto_available'] = has_crypto
        snap['websockets_available'] = has_ws
        snap.setdefault('retry_in', None)
        slug = settings.get('custom_slug') or ''
        snap.setdefault('custom_slug', slug or None)
        snap['has_pin'] = bool(settings.get('access_pin'))
        snap.setdefault('slug_status', None)
        snap.setdefault('slug_error', None)
        if not snap.get('access_url') and slug and settings.get('relay_url'):
            try:
                from tatai.remote.link import RelayEndpoint
                snap['access_url'] = RelayEndpoint(settings['relay_url'], allow_insecure).access_url(slug)
            except ValueError:
                snap['access_url'] = None
        else:
            snap.setdefault('access_url', None)
        snap.setdefault('pending_pairings', 0)
        snap['capabilities'] = {
            remote_routes.FOLDER_BROWSE: bool(settings['allow_folder_browse']),
            remote_routes.GLOBAL_SETTINGS: bool(settings['allow_global_settings']),
        }
        return snap

    def remote_summary(self):
        """Lightweight in-memory remote status summary for GET /api/summary (no I/O, no lazy dep import)."""
        with self._relay_lock:
            service = self._relay_service
            settings_error = self._relay_settings_error
        if settings_error is not None:
            err_reason, err_msg, _ = settings_error
            return {
                'enabled': False,
                'state': 'error',
                'reason': err_reason,
                'message': err_msg,
                'devices': 0,
                'sessions': 0,
                'pending_pairings': 0,
                'online_since': None,
            }
        if service is None:
            return {
                'enabled': False,
                'state': 'disabled',
                'reason': None,
                'message': None,
                'devices': 0,
                'sessions': 0,
                'pending_pairings': 0,
                'online_since': None,
            }
        snap = service.status()
        return {
            'enabled': bool(snap.get('enabled')),
            'state': snap.get('state', 'disabled'),
            'reason': snap.get('reason'),
            'message': snap.get('message'),
            'devices': int(snap.get('devices', 0)),
            'sessions': int(snap.get('sessions', 0)),
            'pending_pairings': int(snap.get('pending_pairings', 0)),
            'online_since': snap.get('online_since'),
        }

    # ----- Feishu direct channel lifecycle ------------------------------------------------------------------

    def set_feishu_runtime_options(self, **options):
        """Configure non-persisted runtime overrides (used by tests for fake transport/connector/secret store)."""
        allowed = {
            'transport', 'connector', 'connector_factory', 'longconn_factory', 'secret_store',
            'clock', 'monotonic', 'sleep', 'rng', 'timeout', 'scan_interval', 'merge_seconds',
            'handler_deadline', 'reconnect_base', 'pong_grace', 'poll',
            'shared_relay_url', 'shared_allow_insecure_loopback', 'shared_ssl_context', 'shared_channel_factory',
        }
        unknown = set(options) - allowed
        if unknown:
            raise ValueError('unknown feishu runtime options: %s' % ', '.join(sorted(unknown)))
        with self._feishu_lock:
            self._feishu_runtime_options.update(options)
            service = self._feishu_service
        if service is not None:
            service.set_runtime_options(**options)

    @property
    def scheduler(self):
        """Return the attached scheduler without initializing it on a permission lookup."""
        return getattr(self, '_scheduler', None)

    # The permission hook uses this view without starting or creating a scheduler.
    schedule_engine = scheduler

    def notify_scheduler_session_idle(self, sid):
        """Signal a started scheduler only; a host hook must never create the scheduler."""
        engine = getattr(self, '_scheduler', None)
        notify = getattr(engine, 'notify_session_idle', None)
        if callable(notify):
            try:
                notify(sid)
            except Exception:
                pass

    def scheduler_engine(self):
        with self._scheduler_lock:
            if self._scheduler is None:
                from tatai.core.schedule_engine import ScheduleEngine
                self._scheduler = ScheduleEngine(self)
            return self._scheduler

    def start_capability_sync(self):
        from tatai.core.capability_sync import board_capability_sync, models

        with self._capability_sync_lock:
            if models.load_config()['enabled']:
                board_capability_sync(self).start()
            else:
                self.stop_capability_sync()

    def stop_capability_sync(self):
        lock = getattr(self, '_capability_sync_lock', None)
        if lock is not None:
            with lock:
                service = getattr(self, 'capability_sync', None)
                if service is not None:
                    service.stop()

    def start_scheduler(self):
        with self._scheduler_lock:
            self.scheduler_engine().start()

    def stop_scheduler(self):
        lock = getattr(self, '_scheduler_lock', None)
        if lock is None:
            return
        with lock:
            if self._scheduler is not None:
                self._scheduler.stop()

    def feishu_service(self):
        with self._feishu_lock:
            if self._feishu_service is None:
                from tatai.integrations.feishu.service import FeishuService
                self._feishu_service = FeishuService(self, runtime_options=self._feishu_runtime_options)
            return self._feishu_service

    def feishu_settings(self):
        return self.feishu_service().public_settings()

    def feishu_status(self):
        return self.feishu_service().status()

    def feishu_summary(self):
        """Lightweight in-memory Feishu summary for GET /api/summary (no I/O, no keychain, no lazy import)."""
        with self._feishu_lock:
            service = self._feishu_service
        if service is None:
            return {
                'enabled': False,
                'configured': False,
                'state': 'disabled',
                'available': False,
                'actions': False,
                'last_error': '',
            }
        return service.summary()

    def feishu_direct_enabled(self):
        """True when direct Feishu channel is enabled and configured with an app_id (no keychain lookup)."""
        with self._feishu_lock:
            service = self._feishu_service
        if service is not None:
            return service.direct_enabled()
        from tatai.integrations.feishu.settings import load_feishu_settings
        try:
            cfg = load_feishu_settings(paths.DATA_DIR)
        except Exception:
            return False
        mode = cfg.get('mode') or ('custom' if cfg.get('app_id') else 'shared')
        return bool(cfg.get('enabled') and (mode == 'shared' or cfg.get('app_id')))

    def configure_feishu(self, payload):
        return self.feishu_service().update_settings(payload)

    def start_feishu(self):
        return self.feishu_service().start()

    def stop_feishu(self):
        with self._feishu_lock:
            service = self._feishu_service
        if service is not None:
            service.stop()

    def register_legacy_feishu_stopper(self, stopper):
        with self._feishu_lock:
            self._legacy_feishu_stoppers.append(stopper)

    def stop_legacy_feishu(self):
        with self._feishu_lock:
            stoppers = list(self._legacy_feishu_stoppers)
        for stopper in stoppers:
            try:
                stopper()
            except Exception:
                pass

    def notify_feishu_activity(self):
        lock = getattr(self, '_feishu_lock', None)
        if lock is None:
            return
        with lock:
            service = getattr(self, '_feishu_service', None)
        if service is not None:
            service.trigger_scan()

    def notify_feishu_question_answered(self, session_id):
        lock = getattr(self, '_feishu_lock', None)
        if lock is None:
            return
        with lock:
            service = getattr(self, '_feishu_service', None)
        if service is not None:
            service.notify_question_answered(session_id)

    def has_configured_peers(self):
        from tatai.remote.peer_hub import PeerStore

        with self._peer_hub_lock:
            if self._peer_hub is not None and self._peer_hub_dir == paths.DATA_DIR:
                return bool(self._peer_hub.list_peers())
            try:
                return bool(PeerStore(paths.DATA_DIR).load())
            except RemoteStorageError:
                return False

    def _refresh_local_viewers_locked(self):
        now = time.monotonic()
        for viewer_id, (_, _, expires) in tuple(self._local_viewers.items()):
            if expires is not None and expires <= now:
                self._local_viewers.pop(viewer_id)
        expires = min((end for _, _, end in self._local_viewers.values() if end is not None), default=None)
        if expires != self._viewer_timer_at:
            if self._viewer_timer is not None:
                self._viewer_timer.cancel()
                self._viewer_timer = None
            self._viewer_timer_at = expires
            if expires is not None:
                timer = threading.Timer(max(0.0, expires - now), self._expire_local_viewers)
                timer.daemon = True
                self._viewer_timer = timer
                timer.start()
        count = sum(visible for visible, _, _ in self._local_viewers.values())
        active = bool(count)
        if active != self._local_viewer_active:
            self._local_viewer_active = active
            if active and (self._peer_hub is not None or self.has_configured_peers()):
                self.peer_hub().set_viewer_active(True)
            elif not active and self._peer_hub is not None:
                self._peer_hub.set_viewer_active(False)
        return count

    def _expire_local_viewers(self):
        with self._peer_hub_lock:
            if self._viewer_timer is threading.current_thread():
                self._viewer_timer = None
                self._viewer_timer_at = None
                self._refresh_local_viewers_locked()

    def register_local_viewer_stream(self, viewer_id, visible=True):
        stream = object()
        with self._peer_hub_lock:
            self._local_viewers[viewer_id] = (visible, stream, None)
            self._refresh_local_viewers_locked()
        return stream

    def unregister_local_viewer_stream(self, viewer_id, stream=None):
        with self._peer_hub_lock:
            current = self._local_viewers.get(viewer_id)
            if current is not None and (stream is None or current[1] is stream):
                del self._local_viewers[viewer_id]
            self._refresh_local_viewers_locked()

    def update_local_viewer(self, viewer_id, visible, closing=False):
        with self._peer_hub_lock:
            _, stream, _ = self._local_viewers.get(viewer_id, (False, None, None))
            if closing or (not visible and stream is None):
                self._local_viewers.pop(viewer_id, None)
            else:
                expires = time.monotonic() + VIEWER_HEARTBEAT_TTL if stream is None else None
                self._local_viewers[viewer_id] = (visible, stream, expires)
            return self._refresh_local_viewers_locked()

    def local_viewer_count(self):
        with self._peer_hub_lock:
            return self._refresh_local_viewers_locked()

    def set_peer_hub_options(self, **options):
        """Non-persisted runtime overrides for PeerHub (used by tests for loopback relay / TLS CA)."""
        allowed = {'allow_insecure_loopback', 'ssl_context', 'viewer_mirror_grace',
                   'viewer_disconnect_grace', 'on_demand_idle', 'mirror_baseline_ttl'}
        unknown = set(options) - allowed
        if unknown:
            raise ValueError('unknown peer_hub options: %s' % ', '.join(sorted(unknown)))
        with self._peer_hub_lock:
            self._peer_hub_options.update(options)
            hub = self._peer_hub
        if hub is not None:
            if 'allow_insecure_loopback' in options:
                hub.allow_insecure_loopback = bool(options['allow_insecure_loopback'])
            if 'ssl_context' in options:
                hub.ssl_context = options['ssl_context']

    def notify_peer_change(self, snapshot):
        with self.events:
            self.peer_event_seq += 1
            peer_id = snapshot['id']
            self.peer_event_snapshots.pop(peer_id, None)
            self.peer_event_snapshots[peer_id] = (self.peer_event_seq, snapshot)
            # Retain recent removals for open streams while bounding churn.
            if len(self.peer_event_snapshots) > 64:
                oldest_removed = next(
                    (key for key, (_, peer) in self.peer_event_snapshots.items() if peer.get('state') == 'removed'),
                    next(iter(self.peer_event_snapshots)),
                )
                del self.peer_event_snapshots[oldest_removed]
            self.events.notify_all()

    def peer_hub(self):
        with self._peer_hub_lock:
            data_dir = paths.DATA_DIR
            if self._peer_hub is None or self._peer_hub_dir != data_dir:
                old = self._peer_hub
                if old is not None:
                    try:
                        old.stop()
                    except Exception:
                        pass
                with self.events:
                    self.peer_event_snapshots.clear()
                from tatai.remote.peer_hub import PeerHub
                self._peer_hub = PeerHub(
                    data_dir,
                    on_peer_change=self.notify_peer_change,
                    auto_activate=self._local_viewer_active,
                    **self._peer_hub_options,
                )
                self._peer_hub_dir = data_dir
            return self._peer_hub

    def stop_peer_hub(self):
        with self._peer_hub_lock:
            hub = self._peer_hub
            self._peer_hub = None
            self._local_viewers.clear()
            self._local_viewer_active = False
            if self._viewer_timer is not None:
                self._viewer_timer.cancel()
                self._viewer_timer = None
                self._viewer_timer_at = None
        if hub is not None:
            hub.stop()

    def record_client_disconnect(self):
        with self._client_disconnect_lock:
            self._client_disconnect_count += 1

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], CLIENT_DISCONNECT_ERRORS):
            self.record_client_disconnect()
            return
        _LOG.exception('event=http_request_error at=%s client=%r',
                       datetime.now(timezone.utc).isoformat(timespec='milliseconds'), client_address)

    def server_close(self):
        if hasattr(self, '_event_stop'):
            self._event_stop.set()
            self.event_wake.set()
        try:
            self.stop_scheduler()
        except Exception:
            _LOG.exception('Unable to stop the schedule engine')
        try:
            self.stop_capability_sync()
        except Exception:
            _LOG.exception('Unable to stop Capability Sync')
        with self.lock:
            stop_resume = getattr(self, '_team_native_resume_stop', None)
            if stop_resume is not None:
                stop_resume.set()
            dispatch_lock = self.worktree_dispatch_lock
            self.worktree_dispatch_lock = None
        approvals = getattr(self, 'approvals', None)
        if approvals is not None and hasattr(approvals, 'close'):
            try:
                approvals.close()
            except Exception:
                pass
        try:
            self.stop_peer_hub()
        except Exception:
            pass
        try:
            self.stop_feishu()
        except Exception:
            pass
        try:
            self.stop_relay()
        except Exception:
            pass
        try:
            self.stop_hook_post_executor()
        except Exception:
            pass
        if dispatch_lock is not None:
            # Let a queue dispatch already in flight finish before closing storage.
            if dispatch_lock.acquire(timeout=5.0):
                dispatch_lock.release()
            else:
                _LOG.warning('Timed out waiting for the Worktree queue to stop')
        self.stop_todo_sink()
        try:
            self.stop_async_persistence()
        except Exception:
            pass
        try:
            storage.close_wal_keeper(paths.DATA_DIR)
            storage.close_wal_keeper(session_hosts.DB)
        except Exception:
            pass
        super().server_close()


def reconcile_active_watch_unread(board):
    """Restore completed replies hidden by the former watch unread suppression."""
    from tatai.core import teams
    from tatai.web.handlers import worktree

    active_watch_armed = schedule_store.active_watch_armed_times()
    if not active_watch_armed:
        return
    team_summaries = teams.all_team_summaries()
    deploy_records = worktree.deployment_records(board)
    deploy_waiting_sids = {
        sid for sid in active_watch_armed if sid in deploy_records
        and worktree.handoff_completion_suppressed(board, sid, record=deploy_records[sid])
    }

    changed = False
    with board.lock:
        for sid, armed_at in active_watch_armed.items():
            task = board.sessions.get(sid)
            if (not task or task.get('status') != 'completed' or task.get('app_unread')
                    or task.get('last_event') in {'turn_aborted', 'board_stopped', 'stopped_by_board'}
                    or sid in deploy_waiting_sids
                    or task.get('handoff_report_pending') or task.get('worktree_deploy_running')):
                continue
            last_activity = task.get('last_activity_at') or task.get('updated_at') or 0
            team_pub = (team_summaries.get(sid) or {}).get('public')
            if (worktree.is_background_turn_trigger(task.get('last_turn_trigger_kind'))
                    or worktree.is_background_turn_trigger((team_pub or {}).get('last_turn_trigger_kind'))):
                continue
            if (last_activity > board.read_markers.get(sid, 0)
                    and worktree.watch_handoff_suppressed(task, watch_armed_at=armed_at, team=team_pub)):
                task['app_unread'] = True
                changed = True
    if changed:
        persist_observed(board)


def _settle_worktree_deploy_report(board, sid, followup, *, completed):
    from tatai.core import team_orchestrator
    from tatai.web.handlers import worktree

    if team_orchestrator.is_team_run_active(sid):
        return False, False
    is_report = worktree.is_post_deploy_report_followup(followup)
    try:
        if is_report:
            worktree.finish_post_deploy_report(board, sid, followup.get('client_request_id'), completed=completed)
        elif completed and followup.get('confirmation_stage') != 'restating':
            allow_cancel = not (followup.get('guest_name') or followup.get('guest_tool_policy')
                                or followup.get('workflow_read_only') or followup.get('internal_team_step'))
            if allow_cancel:
                worktree.apply_agent_deploy_callback_cancel(board, sid)
            return False, worktree.prepare_post_deploy_report_wait(
                board, sid, request_id=followup.get('client_request_id'))
    except Exception:
        _LOG.exception('Unable to update deployment report state for %s', sid)
    return is_report, False


def _notify_feishu(board):
    fn = getattr(board, 'notify_feishu_activity', None)
    if callable(fn):
        fn()


def _save_observed_turn_sources(board, directory, rows):
    """Persist Board-owned turn metadata alongside observed rows without changing their schema."""
    from tatai.web.handlers.worktree import BACKGROUND_SILENT_HANDOFF_TRIGGERS

    saved = vars(board).setdefault('_saved_turn_sources', {})
    for row in rows:
        kind, sid = row.get('last_turn_trigger_kind'), row.get('session_id')
        if (not isinstance(kind, str) or kind not in BACKGROUND_SILENT_HANDOFF_TRIGGERS | {'human'}
                or not isinstance(sid, str) or not SESSION_ID_RE.fullmatch(f'{sid}.jsonl')):
            continue
        active = row.get('_active_background_turn_kind') == kind and row.get('status') == 'running'
        source = {'kind': kind, 'prompt_at': row.get('prompt_at'), 'active': active}
        if active:
            source.update(activity_at=row.get('_bg_prev_activity_at'), app_unread=bool(row.get('_bg_prev_app_unread')))
        if saved.get(sid) == source:
            continue

        def update(prefs):
            previous = prefs.get('turn_source') or {}
            if (previous.get('prompt_at') or 0) > (source['prompt_at'] or 0):
                return prefs
            return {**prefs, 'turn_source': source}

        saved[sid] = storage.update_session_prefs(directory, _TURN_SOURCE_PREFS, sid, update)['turn_source']


def _single_model_turn_kind(board, sid, followup, task=None):
    """Resolve one dispatch, never an arbitrary earlier trigger on the same session."""
    from tatai.core import turn_triggers
    from tatai.web.handlers import worktree

    kind = followup.get('system_trigger_kind') or (task or {}).get('_active_background_turn_kind')
    if worktree.is_background_turn_trigger(kind):
        return kind
    request_id = followup.get('client_request_id')
    if request_id:
        triggers = turn_triggers.load_session_triggers(sid, [request_id], data_dir=getattr(board, 'data_dir', None))
        trigger = triggers.get(request_id)
        if worktree.is_background_turn_trigger(trigger):
            return trigger['kind']
    if worktree.is_background_turn_trigger(request_id=request_id, followup=followup):
        return 'post_deploy_continue' if (request_id or '').startswith('worktree_post_deploy_') else 'schedule'
    return 'human'


def _clear_background_activity(task):
    for key in _BACKGROUND_ACTIVITY_FIELDS:
        task.pop(key, None)


def _followup_needs_attention(state):
    return bool(state.get('confirmation_pending') or state.get('awaiting_question')
                or state.get('status') in {'needs_approval', 'awaiting_question'})


def _start_single_model_activity(task, kind):
    task['last_turn_trigger_kind'] = kind
    if kind == 'human':
        _clear_background_activity(task)
        return
    task['_active_background_turn_kind'] = kind
    task.setdefault('_bg_prev_activity_at', task.get('last_activity_at') or task.get('updated_at') or 0)
    task.setdefault('_bg_prev_app_unread', bool(task.get('app_unread')))
    task['last_activity_at'] = task['_bg_prev_activity_at']


def _restore_background_activity(task, seen_at):
    if '_bg_prev_activity_at' in task:
        activity_at = task['_bg_prev_activity_at']
        task['last_activity_at'] = activity_at
        task['app_unread'] = bool(task.get('_bg_prev_app_unread') and (activity_at or 0) > seen_at)


def _read_activity(task):
    return tuple(task.get(key) for key in (
        'turn_id', 'prompt_at', 'turn_started_at', 'last_activity_at', 'updated_at', 'completed_at', 'status',
    ))


def board_archived(task, archived_at):
    """Archived in the board until a new turn starts or finishes after the archive.

    A running session can be archived too and stays hidden while that same turn
    works; once a newer turn starts (turn_started_at / prompt_at > archived_at)
    or the session completes with activity newer than the archive, it returns.
    """
    if not isinstance(archived_at, (int, float)):
        return False
    if task.get('status') == 'running':
        started = [
            v for v in (task.get('turn_started_at'), task.get('prompt_at'))
            if isinstance(v, (int, float))
        ]
        if started and max(started) > archived_at:
            return False
        return True
    return (task.get('last_activity_at') or task.get('updated_at') or 0) <= archived_at


def _clear_expired_archive_locked(board, session_id, task):
    """Drop an archived_sessions entry once newer activity has already unarchived it."""
    marks = getattr(board, 'archived_sessions', None)
    if not isinstance(marks, dict) or not isinstance(task, dict):
        return None
    archived_at = marks.get(session_id)
    if archived_at is None or board_archived(task, archived_at):
        return None
    return marks.pop(session_id)


def _delete_expired_archive(session_id, archived_at):
    directory, _ = _state_target('archived_sessions', paths.ARCHIVED_FILE, _INITIAL_ARCHIVED_FILE)
    try:
        with storage.open_db(directory) as conn, storage.write_transaction(conn):
            # A new archive request may have committed while the lock was released.
            conn.execute('DELETE FROM archived_sessions WHERE session_id=? AND archived_at=?',
                         (session_id, archived_at))
    except (sqlite3.Error, OSError):
        pass
