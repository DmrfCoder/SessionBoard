"""The board itself: the HTTP server object that holds every observed session, follow-up state and
read/archive marks, restores them at start-up and persists them, plus the observation window."""
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import threading
import time

import antigravity_sessions
from app_questions import QuestionService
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
from tatai.web.auth import AuthManager, load_or_create_connector_token

_INITIAL_CREATED_THREADS_FILE = paths.CREATED_THREADS_FILE
_INITIAL_READ_MARKERS_FILE = paths.READ_MARKERS_FILE
_INITIAL_ARCHIVED_FILE = paths.ARCHIVED_FILE
_INITIAL_FOLLOWUP_REQUESTS_FILE = paths.FOLLOWUP_REQUESTS_FILE


def _state_target(kind, current_path, initial_path):
    data_dir = storage.resolve_patched_data_dir(current_path, initial_path, paths.DATA_DIR)
    extra = {kind: Path(current_path)} if Path(current_path) != Path(initial_path) else None
    return data_dir, extra


def observation_boundary(now):
    """Keep the task window across service restarts, but reset after a Mac reboot."""
    try:
        boot = subprocess.check_output(['/usr/sbin/sysctl', '-n', 'kern.boottime'], text=True, timeout=1)
        boot_id = int(re.search('sec = (\\d+)', boot).group(1))
    except (OSError, subprocess.SubprocessError, AttributeError, ValueError):
        boot_id = None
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


class Board(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler):
        super().__init__(address, handler)
        self.booted_at = time.time()
        self.events = threading.Condition()
        self.event_seq = 0
        self.observed_since = observation_boundary(self.booted_at)
        self.sessions = {}
        self.observed_sessions_path = paths.DATA_DIR / 'observed-sessions.json'
        self.excluded_sessions = set()
        self._pending_observed_deletions = set()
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
                self.sessions = {sid: task for (sid, task) in created.items() if isinstance(task, dict) and SESSION_ID_RE.fullmatch(f'{sid}.jsonl')}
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
        pruned_created = False
        try:
            from tatai.hosts.antigravity.app import prune_phantom_antigravity_launches
            phantom_sids = prune_phantom_antigravity_launches(
                self.sessions,
                has_transcript=lambda nid: antigravity_sessions.find_transcript(nid) is not None,
            )
            if phantom_sids:
                for sid in phantom_sids:
                    removed = self.sessions.pop(sid, None)
                    if isinstance(removed, dict) and removed.get('created_by_board'):
                        pruned_created = True
                    self._pending_observed_deletions.add(sid)
                pruned_restored = True
        except Exception:
            pass
        for row in session_hosts.observed_sessions():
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
        self.lock = threading.RLock()
        self.worktree_dispatch_lock = threading.Lock()
        self.worktree_gc_lock = threading.Lock()
        self._team_native_resume_stop = threading.Event()
        self.transcript_lock = threading.RLock()
        self.usage_lock = threading.Lock()
        self.aiden_usage_lock = threading.Lock()
        self.token = secrets.token_urlsafe(32)
        self.connector_token = load_or_create_connector_token(paths.DATA_DIR)
        self.auth = AuthManager(board_token=self.token, connector_token=self.connector_token)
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
            from tatai.web.handlers.sessions import load_custom_titles
            load_custom_titles(self)
        except (OSError, ValueError):
            self.custom_titles = {}
        try:
            restore_queued_cli_followups(self)
        except Exception:
            pass
        try:
            from tatai.core import team_orchestrator
            team_orchestrator.reconcile_interrupted_team_sessions(self)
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
            dispatch_idle_worktree_gc(self, force=True)
        except Exception as exc:
            print('Worktree idle cleanup failed: ' + str(exc)[:200], file=__import__('sys').stderr)

    def mark_observed_deleted(self, *sids):
        """Queue observed-session IDs for removal on the next `save_observed_sessions()` without blacklisting them."""
        with self.lock:
            pending = getattr(self, '_pending_observed_deletions', None)
            if not isinstance(pending, set):
                pending = self._pending_observed_deletions = set()
            for sid in sids:
                if isinstance(sid, str) and sid:
                    pending.add(sid)

    def save_observed_sessions(self):
        from tatai.storage.wal_keeper import db_and_wal_signature, file_signature
        with self.lock:
            rows = []
            for row in self.sessions.values():
                if row.get('_worktree_wait_placeholder'):
                    continue
                try:
                    rows.append(observed_sessions.metadata(row))
                except ValueError:
                    continue
            pending_deletions = set(getattr(self, '_pending_observed_deletions', ()) or ())
            # Never delete a session that is currently live in memory.
            pending_deletions.difference_update(self.sessions.keys())
            excluded = set(self.excluded_sessions) | pending_deletions
            obs_path = Path(self.observed_sessions_path)
            if obs_path.name == observed_sessions.STANDARD_FILENAME:
                storage_sig = ('sqlite', str(obs_path.parent), db_and_wal_signature(storage.db_path(obs_path.parent)))
            else:
                storage_sig = ('json', str(obs_path), file_signature(obs_path))
            sorted_rows = sorted(rows, key=lambda r: r['session_id'])
            payload_key = json.dumps(
                {'rows': sorted_rows, 'excluded': sorted(excluded)},
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            )
            if (
                getattr(self, '_last_observed_save_key', None) == payload_key
                and getattr(self, '_last_observed_save_sig', None) == storage_sig
            ):
                if isinstance(getattr(self, '_pending_observed_deletions', None), set):
                    self._pending_observed_deletions.difference_update(pending_deletions)
                return
            observed_sessions.upsert(self.observed_sessions_path, rows, excluded=excluded)
            if isinstance(getattr(self, '_pending_observed_deletions', None), set):
                self._pending_observed_deletions.difference_update(pending_deletions)
            if obs_path.name == observed_sessions.STANDARD_FILENAME:
                post_sig = ('sqlite', str(obs_path.parent), db_and_wal_signature(storage.db_path(obs_path.parent)))
            else:
                post_sig = ('json', str(obs_path), file_signature(obs_path))
            self._last_observed_save_key = payload_key
            self._last_observed_save_sig = post_sig

    def record_followup_request(self, session_id, request_id):
        """Persist accepted IDs before dispatch so retries cannot deliver twice."""
        now = time.time()
        self.followup_requests[f'{session_id}:{request_id}'] = now
        if len(self.followup_requests) > 2000:
            latest = sorted(self.followup_requests.items(), key=lambda pair: pair[1], reverse=True)[:1000]
            self.followup_requests = dict(latest)
        fr_dir, fr_extra = _state_target('followup_requests', paths.FOLLOWUP_REQUESTS_FILE, _INITIAL_FOLLOWUP_REQUESTS_FILE)
        storage.record_followup_request(fr_dir, session_id, request_id, now, extra_sources=fr_extra)

    def save_created_threads(self):
        with self.lock:
            created = {
                sid: task for sid, task in self.sessions.items()
                if task.get('created_by_board') and not task.get('_worktree_wait_placeholder')
            }
            ct_dir, ct_extra = _state_target('created_threads', paths.CREATED_THREADS_FILE, _INITIAL_CREATED_THREADS_FILE)
            storage.save_created_threads(ct_dir, created, extra_sources=ct_extra)
        persist_observed(self)

    def reconcile_created_team_thread(self, session_id, settlement, *, stale_only=False):
        """Settle the existing created-thread row without rebuilding other session records."""
        ct_dir, _ = _state_target('created_threads', paths.CREATED_THREADS_FILE, _INITIAL_CREATED_THREADS_FILE)
        if not storage.db_exists(ct_dir):
            return False
        with self.lock, storage.open_db(ct_dir) as conn, storage.write_transaction(conn):
            row = conn.execute(
                'SELECT payload_json FROM created_threads WHERE session_id=?', (session_id,),
            ).fetchone()
            if row is None:
                return False
            payload = json.loads(row['payload_json'])
            if stale_only and payload.get('status') != 'running' and not payload.get('status_pending'):
                return False
            payload.update(settlement)
            conn.execute(
                'UPDATE created_threads SET updated_at=?, payload_json=? WHERE session_id=?',
                (payload['updated_at'], json.dumps(payload, ensure_ascii=False, allow_nan=False), session_id),
            )
        return True

    def mark_read(self, session_id):
        from tatai.web.handlers.worktree import mark_conflict_guard_read

        with self.lock:
            task = self.sessions.get(session_id)
            if task is None:
                return False
            _, view = single_model_task_view(self, task)
            seen_at = mark_conflict_guard_read(self, session_id, task=view)
            if seen_at is None:
                seen_at = view.get('last_activity_at') or view.get('updated_at') or 0
            new_seen = max(self.read_markers.get(session_id, 0), seen_at)
            self.read_markers[session_id] = new_seen
            rm_dir, rm_extra = _state_target('read_markers', paths.READ_MARKERS_FILE, _INITIAL_READ_MARKERS_FILE)
            storage.save_read_marker(rm_dir, session_id, new_seen, extra_sources=rm_extra)
            # The reply has been seen: clear the "finished with a new reply" flag so later activity that is not
            # a reply (a CLI process exiting after its turn, child/worker hook events, metadata refreshes) cannot
            # turn the session unread again. Only the next real turn end sets it back. Codex mirrors its desktop
            # app's own unread state, so it keeps that sync.
            cleared = bool(task.get('app_unread')) and task.get('provider') != 'codex'
            if cleared:
                task['app_unread'] = False
        if cleared:
            persist_observed(self)
        self.bump_event_seq()
        return True

    def advance_read_marker(self, session_id, seen_at):
        """Monotonically advance `read_markers[session_id]` from desktop host view state."""
        if not isinstance(seen_at, (int, float)) or isinstance(seen_at, bool) or seen_at <= 0:
            return False
        changed = False
        with self.lock:
            if session_id not in self.sessions:
                return False
            prev = self.read_markers.get(session_id, 0)
            if seen_at > prev:
                self.read_markers[session_id] = float(seen_at)
                rm_dir, rm_extra = _state_target('read_markers', paths.READ_MARKERS_FILE, _INITIAL_READ_MARKERS_FILE)
                storage.save_read_marker(rm_dir, session_id, float(seen_at), extra_sources=rm_extra)
                changed = True
        if changed:
            self.bump_event_seq()
        return changed

    def set_archived(self, session_id, archived):
        """Hide a session in the board only; the host's own session is untouched.

        New activity after the archive time brings the session back by itself.
        """
        with self.lock:
            if session_id not in self.sessions:
                return False
            marks = getattr(self, 'archived_sessions', None)
            if marks is None:
                marks = self.archived_sessions = {}
            archived_at = time.time() if archived else None
            ar_dir, ar_extra = _state_target('archived_sessions', paths.ARCHIVED_FILE, _INITIAL_ARCHIVED_FILE)
            storage.set_archived_session(ar_dir, session_id, archived_at, extra_sources=ar_extra)
            if archived:
                marks[session_id] = archived_at
            else:
                marks.pop(session_id, None)
        bump = getattr(self, 'bump_event_seq', None)
        if callable(bump):
            bump()
        return True

    def record_rollout_event(self, session_id, event, when, turn_id=None, title=None):
        completed_root = False
        with self.lock:
            if session_id in self.excluded_sessions:
                return
            if cli_continuations.root_for_child(session_id, 'codex') is not None:
                self.sessions.pop(session_id, None)
                return
            current = self.sessions.get(session_id)
            if event == 'task_started':
                if current is None:
                    current = {'session_id': session_id, 'title': '未命名任务', 'created_at': when}
                    self.sessions[session_id] = current
                if when >= current.get('updated_at', 0):
                    current.pop('completed_at', None)
                    current.update(observed_by_board=True, status_pending=False, status='running', turn_id=turn_id, updated_at=when, last_activity_at=max(current.get('last_activity_at', 0), when), last_event=event, prompt_at=when)
                    _clear_settled_followup(self, session_id)
                    _clear_expired_archive_locked(self, session_id, current)
            elif event == 'user_message' and current is not None:
                if title and observed_sessions.is_ignored_background_session(current, title=title, prompt=title):
                    self.excluded_sessions.add(session_id)
                    self.sessions.pop(session_id, None)
                    self.followups.pop(session_id, None)
                    persist_observed(self)
                    return
                if title and current.get('title') in {'未命名任务', 'Untitled task'}:
                    current['title'] = title
                if when >= current.get('updated_at', 0):
                    from tatai.web.handlers.worktree import observe_conflict_guard_user_prompt
                    observe_conflict_guard_user_prompt(self, session_id, title, when)
                    _clear_settled_followup(self, session_id)
            elif event in {'task_complete', 'turn_aborted'} and current is not None:
                from tatai.core import team_orchestrator
                if (not current.get('turn_id') or current['turn_id'] == turn_id) and when >= current.get('updated_at', 0):
                    if team_orchestrator.is_team_run_active(session_id):
                        current.update(observed_by_board=True, worker_status='completed', updated_at=when, last_activity_at=max(current.get('last_activity_at', 0), when), last_event=event)
                    else:
                        current.update(observed_by_board=True, status_pending=False, status='completed', updated_at=when, completed_at=when, last_activity_at=max(current.get('last_activity_at', 0), when), last_event=event)
                        _clear_expired_archive_locked(self, session_id, current)
                        completed_root = session_id in pending_cli_followups(self)

        persist_observed(self)
        if event in {'task_complete', 'turn_aborted'}:
            wake_worktree_waiters(self)
            from tatai.core import team_orchestrator
            if not team_orchestrator.is_team_run_active(session_id):
                _notify_feishu(self)
        if completed_root:
            threading.Thread(target=dispatch_ready_cli_followups, args=(self,), daemon=True).start()

    def update_followup(self, session_id, **values):
        stats_provider = None
        stats_path = None
        cleaned_model = None
        dispatch_queued_next = False
        if 'model' in values:
            cleaned_model = observed_sessions.clean_model_name(values.pop('model'))
            if cleaned_model:
                values['model'] = cleaned_model
        if values.get('status') == 'failed' and values.get('error') and not values.get('stopped'):
            values['error'] = _friendly_turn_error(values['error'])
        with self.lock:
            state = self.followups.get(session_id)
            if state is None:
                return
            state.update(values)
            state['updated_at'] = time.time()
            task = self.sessions.get(session_id)
            if task and cleaned_model:
                task['model'] = cleaned_model
            if task and values.get('status') == 'running':
                now = time.time()
                submitted_at = state.get('submitted_at')
                prompt_ts = submitted_at if isinstance(submitted_at, (int, float)) else now
                prev_prompt = task.get('prompt_at')
                next_prompt = max(prev_prompt, prompt_ts) if isinstance(prev_prompt, (int, float)) else prompt_ts
                task.update(observed_by_board=True, status_pending=False, status='running', updated_at=now, last_activity_at=now, last_event='browser_followup', prompt_at=next_prompt)
                task.pop('completed_at', None)
                task.pop('last_error', None)
                _clear_expired_archive_locked(self, session_id, task)
                if values.get('turn_id'):
                    task['turn_id'] = values['turn_id']
                    if state.get('confirmation_stage') == 'restating':
                        bind_board_turn(session_id, values['turn_id'])
            elif task and values.get('status') in {'completed', 'failed'}:
                from tatai.core import team_orchestrator
                team_root_busy = team_orchestrator.is_team_run_active(session_id)
                now = time.time()
                if team_root_busy:
                    task.update(
                        observed_by_board=True,
                        worker_status=values.get('status'),
                        updated_at=now,
                        last_activity_at=now,
                    )
                else:
                    started = task.pop('turn_started_at', None)
                    # A host Stop can be followed by a second completion from the same board request.
                    if not (task.get('provider') == 'antigravity' and task.get('status') == 'completed'
                            and task.get('completed_at')
                            and (state.get('submitted_at') or 0) <= task['completed_at']):
                        task.update(updated_at=now, completed_at=now, last_activity_at=now, last_event='browser_followup')
                    task.update(observed_by_board=True, status_pending=False, status='completed',
                                app_unread=(values.get('status') == 'completed'))
                    _clear_expired_archive_locked(self, session_id, task)
                    if isinstance(started, (int, float)):
                        task['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                    if values.get('status') == 'failed' and values.get('error') and not values.get('stopped'):
                        task['last_error'] = values['error'][:300]
                    elif values.get('status') == 'completed':
                        task.pop('last_error', None)
                stats_provider = task.get('provider')
                try:
                    active_native = cli_continuations.active_native_id(session_id, task.get('native_session_id'))
                except (sqlite3.Error, OSError):
                    active_native = task.get('native_session_id')
                if stats_provider == 'claude' and active_native:
                    stats_path = claude_sessions.find_transcript(active_native)
                elif stats_provider == 'antigravity' and active_native:
                    stats_path = antigravity_sessions.find_transcript(active_native)
                if not team_root_busy and (values.get('status') == 'completed' or values.get('stopped')) and has_queued_followups(self, session_id):
                    dispatch_queued_next = True
            confirmation_stage = state.get('confirmation_stage')
            outbox_req_id = state.get('client_request_id')
            outbox_status = state.get('status')
            outbox_stopped = bool(state.get('stopped'))
            outbox_error = state.get('error')
            bridge_obj = state.get('bridge')
            stop_pending = bool(
                (getattr(bridge_obj, 'stop_requested', None) and bridge_obj.stop_requested.is_set())
                or (getattr(bridge_obj, 'interrupt_requested', None) and bridge_obj.interrupt_requested.is_set())
            )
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
        if dispatch_queued_next:
            threading.Thread(target=dispatch_ready_cli_followups, args=(self,), daemon=True).start()
        if stats_path:
            stats = dict(claude_sessions.turn_stats(stats_path) if stats_provider == 'claude' else antigravity_sessions.turn_stats(stats_path))
            if 'model' in stats:
                cleaned_stat_model = observed_sessions.clean_model_name(stats.pop('model'))
                if cleaned_stat_model:
                    stats['model'] = cleaned_stat_model
            if stats:
                with self.lock:
                    task = self.sessions.get(session_id)
                    if task is not None:
                        task.update(stats)
        if values.get('status') == 'completed':
            if confirmation_stage == 'restating':
                pending_now = pending_board_request(session_id) or {}
                awaiting = True if pending_now.get('phase') == 'awaiting' else finish_board_restatement(session_id)
                with self.lock:
                    state = self.followups.get(session_id)
                    if state:
                        state['confirmation_pending'] = awaiting
                        state['original_prompt'] = editable_prompt((pending_board_request(session_id) or {}).get('prompt')) if awaiting else None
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
        if values.get('status') in {'completed', 'failed'}:
            wake_worktree_waiters(self)
            from tatai.core import team_orchestrator
            if not team_orchestrator.is_team_run_active(session_id):
                _notify_feishu(self)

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

    def bump_event_seq(self):
        """Advance event_seq and wake all /api/events SSE streams."""
        with self.events:
            self.event_seq += 1
            self.events.notify_all()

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
        return RelayService(config, listener=self._on_relay_event, share_store=shares)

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

    def set_peer_hub_options(self, **options):
        """Non-persisted runtime overrides for PeerHub (used by tests for loopback relay / TLS CA)."""
        allowed = {'allow_insecure_loopback', 'ssl_context'}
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
                from tatai.remote.peer_hub import PeerHub
                self._peer_hub = PeerHub(
                    data_dir,
                    allow_insecure_loopback=bool(self._peer_hub_options.get('allow_insecure_loopback', False)),
                    ssl_context=self._peer_hub_options.get('ssl_context'),
                )
                self._peer_hub_dir = data_dir
            return self._peer_hub

    def stop_peer_hub(self):
        with self._peer_hub_lock:
            hub = self._peer_hub
            self._peer_hub = None
        if hub is not None:
            hub.stop()

    def server_close(self):
        with self.lock:
            stop_resume = getattr(self, '_team_native_resume_stop', None)
            if stop_resume is not None:
                stop_resume.set()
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
            storage.close_wal_keeper(paths.DATA_DIR)
            storage.close_wal_keeper(session_hosts.DB)
        except Exception:
            pass
        super().server_close()


def _notify_feishu(board):
    fn = getattr(board, 'notify_feishu_activity', None)
    if callable(fn):
        fn()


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
    if not isinstance(marks, dict) or session_id not in marks or not isinstance(task, dict):
        return False
    if board_archived(task, marks.get(session_id)):
        return False
    marks.pop(session_id, None)
    ar_dir, ar_extra = _state_target('archived_sessions', paths.ARCHIVED_FILE, _INITIAL_ARCHIVED_FILE)
    try:
        storage.set_archived_session(ar_dir, session_id, None, extra_sources=ar_extra)
    except (sqlite3.Error, OSError):
        pass
    return True
