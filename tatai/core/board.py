"""The board itself: the HTTP server object that holds every observed session, follow-up state and
read/archive marks, restores them at start-up and persists them, plus the observation window."""
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time

import antigravity_sessions
from app_questions import QuestionService
from app_server_bridge import query_app_server
import claude_sessions
import cli_continuations
from confirmation_gate import bind_board_turn, cancel_board_request, finish_board_execution, finish_board_restatement, pending_board_request
import followup_outbox
import observed_sessions
import session_hosts

from tatai import identity, paths
from tatai.core.dispatch import dispatch_ready_cli_followups
from tatai.core.followup_state import _clear_settled_followup, pending_cli_followups
from tatai.core.ids import SESSION_ID_RE
from tatai.core.observed import persist_observed
from tatai.core.permissions import PERMISSIONS_FILENAME, PermissionSettings, create_board_approvals
from tatai.core.prompts import editable_prompt
from tatai.hosts.codex.app import cached_codex_suggestions
from tatai.web.auth import AuthManager, load_or_create_connector_token


def observation_boundary(now):
    """Keep the task window across service restarts, but reset after a Mac reboot."""
    state_path = paths.DATA_DIR / 'observation-boundary.json'
    try:
        boot = subprocess.check_output(['/usr/sbin/sysctl', '-n', 'kern.boottime'], text=True, timeout=1)
        boot_id = int(re.search('sec = (\\d+)', boot).group(1))
    except (OSError, subprocess.SubprocessError, AttributeError, ValueError):
        boot_id = None
    try:
        state = json.loads(state_path.read_text(encoding='utf-8'))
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
        temporary = state_path.with_name(f'.{state_path.name}.{os.getpid()}')
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 384)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            json.dump({'boot_id': boot_id, 'observed_since': start}, output)
        os.replace(temporary, state_path)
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
        try:
            created = json.loads(paths.CREATED_THREADS_FILE.read_text(encoding='utf-8'))
            if isinstance(created, dict):
                self.sessions = {sid: task for (sid, task) in created.items() if isinstance(task, dict) and SESSION_ID_RE.fullmatch(f'{sid}.jsonl')}
        except (OSError, ValueError):
            pass
        try:
            restored = observed_sessions.read(self.observed_sessions_path, restoring=True)
            self.excluded_sessions.update(cached_codex_suggestions(restored, self.sessions))
            for sid, row in restored.items():
                if sid in self.excluded_sessions:
                    continue
                if sid not in self.sessions or row['updated_at'] >= self.sessions[sid].get('updated_at', 0):
                    self.sessions[sid] = row
            for sid, row in list(self.sessions.items()):
                self.sessions[sid] = observed_sessions.metadata(row, restoring=True)
        except (OSError, ValueError, TypeError) as exc:
            print('SessionBoard observation metadata unavailable: ' + str(exc)[:200], file=__import__('sys').stderr)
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
        self.lock = threading.RLock()
        self.transcript_lock = threading.RLock()
        self.usage_lock = threading.Lock()
        self.token = secrets.token_urlsafe(32)
        self.connector_token = load_or_create_connector_token(paths.DATA_DIR)
        self.auth = AuthManager(board_token=self.token, connector_token=self.connector_token)
        self.permissions = PermissionSettings(paths.DATA_DIR / PERMISSIONS_FILENAME, board=self)
        self.approvals = create_board_approvals(self, self.permissions)
        try:
            markers = json.loads(paths.READ_MARKERS_FILE.read_text(encoding='utf-8'))
            self.read_markers = markers if isinstance(markers, dict) else {}
        except (OSError, ValueError):
            self.read_markers = {}
        try:
            archived = json.loads(paths.ARCHIVED_FILE.read_text(encoding='utf-8'))
            self.archived_sessions = {k: v for k, v in archived.items() if isinstance(v, (int, float))} if isinstance(archived, dict) else {}
        except (OSError, ValueError):
            self.archived_sessions = {}
        try:
            requests = json.loads(paths.FOLLOWUP_REQUESTS_FILE.read_text(encoding='utf-8'))
            self.followup_requests = requests if isinstance(requests, dict) else {}
        except (OSError, ValueError):
            self.followup_requests = {}

    def server_close(self):
        approvals = getattr(self, 'approvals', None)
        if approvals is not None and hasattr(approvals, 'close'):
            try:
                approvals.close()
            except Exception:
                pass
        super().server_close()

    def save_observed_sessions(self):
        with self.lock:
            rows = []
            for row in self.sessions.values():
                try:
                    rows.append(observed_sessions.metadata(row))
                except ValueError:
                    continue
            observed_sessions.upsert(self.observed_sessions_path, rows, excluded=self.excluded_sessions)

    def record_followup_request(self, session_id, request_id):
        """Persist accepted IDs before dispatch so retries cannot deliver twice."""
        self.followup_requests[f'{session_id}:{request_id}'] = time.time()
        if len(self.followup_requests) > 2000:
            latest = sorted(self.followup_requests.items(), key=lambda pair: pair[1], reverse=True)[:1000]
            self.followup_requests = dict(latest)
        temporary = paths.FOLLOWUP_REQUESTS_FILE.with_name(f'.{paths.FOLLOWUP_REQUESTS_FILE.name}.{os.getpid()}.{threading.get_ident()}')
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 384)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            json.dump(self.followup_requests, output)
        os.replace(temporary, paths.FOLLOWUP_REQUESTS_FILE)

    def save_created_threads(self):
        created = {sid: task for (sid, task) in self.sessions.items() if task.get('created_by_board')}
        temporary = paths.CREATED_THREADS_FILE.with_name(f'.{paths.CREATED_THREADS_FILE.name}.{os.getpid()}.{threading.get_ident()}')
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 384)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            json.dump(created, output, ensure_ascii=False)
        os.replace(temporary, paths.CREATED_THREADS_FILE)
        persist_observed(self)

    def mark_read(self, session_id):
        with self.lock:
            task = self.sessions.get(session_id)
            if task is None:
                return False
            seen_at = task.get('last_activity_at', task.get('updated_at', 0))
            self.read_markers[session_id] = max(self.read_markers.get(session_id, 0), seen_at)
            temporary = paths.READ_MARKERS_FILE.with_name(f'.{paths.READ_MARKERS_FILE.name}.{os.getpid()}.{threading.get_ident()}')
            descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 384)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                json.dump(self.read_markers, output)
            os.replace(temporary, paths.READ_MARKERS_FILE)
            return True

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
            if archived:
                marks[session_id] = time.time()
            else:
                marks.pop(session_id, None)
            temporary = paths.ARCHIVED_FILE.with_name(f'.{paths.ARCHIVED_FILE.name}.{os.getpid()}.{threading.get_ident()}')
            descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 384)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                json.dump(marks, output)
            os.replace(temporary, paths.ARCHIVED_FILE)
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
                    current.update(observed_by_board=True, status_pending=False, status='running', turn_id=turn_id, updated_at=when, last_activity_at=max(current.get('last_activity_at', 0), when), last_event=event, prompt_at=when)
                    _clear_settled_followup(self, session_id)
            elif event == 'user_message' and current is not None:
                if title and current.get('title') in {'未命名任务', 'Untitled task'}:
                    current['title'] = title
                if when >= current.get('updated_at', 0):
                    _clear_settled_followup(self, session_id)
            elif event in {'task_complete', 'turn_aborted'} and current is not None:
                if (not current.get('turn_id') or current['turn_id'] == turn_id) and when >= current.get('updated_at', 0):
                    current.update(observed_by_board=True, status_pending=False, status='completed', updated_at=when, last_activity_at=max(current.get('last_activity_at', 0), when), last_event=event)
                    completed_root = session_id in pending_cli_followups(self)

        persist_observed(self)
        if completed_root:
            threading.Thread(target=dispatch_ready_cli_followups, args=(self,), daemon=True).start()

    def update_followup(self, session_id, **values):
        stats_provider = None
        stats_path = None
        cleaned_model = None
        if 'model' in values:
            cleaned_model = observed_sessions.clean_model_name(values.pop('model'))
            if cleaned_model:
                values['model'] = cleaned_model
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
                task.update(observed_by_board=True, status_pending=False, status='running', updated_at=time.time(), last_activity_at=time.time(), last_event='browser_followup', prompt_at=task.get('prompt_at') or time.time())
                if values.get('turn_id'):
                    task['turn_id'] = values['turn_id']
                    if state.get('confirmation_stage') == 'restating':
                        bind_board_turn(session_id, values['turn_id'])
            elif task and values.get('status') in {'completed', 'failed'}:
                now = time.time()
                started = task.pop('turn_started_at', None)
                task.update(observed_by_board=True, status_pending=False, status='completed', updated_at=now, last_activity_at=now, last_event='browser_followup', app_unread=(values.get('status') == 'completed'))
                if isinstance(started, (int, float)):
                    task['last_turn_duration_ms'] = max(0, round((now - started) * 1000))
                if values.get('status') == 'failed' and values.get('error') and not values.get('stopped'):
                    task['last_error'] = values['error'][:300]
                elif values.get('status') == 'completed':
                    task.pop('last_error', None)
                stats_provider = task.get('provider')
                active_native = cli_continuations.active_native_id(session_id, task.get('native_session_id'))
                if stats_provider == 'claude' and active_native:
                    stats_path = claude_sessions.find_transcript(active_native)
                elif stats_provider == 'antigravity' and active_native:
                    stats_path = antigravity_sessions.find_transcript(active_native)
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
            followup_outbox.sync_from_followup(
                session_id,
                outbox_req_id,
                status=outbox_status,
                stopped=outbox_stopped,
                error=outbox_error,
            )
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
            cancel_board_request(session_id)

        persist_observed(self)

    def available_models(self):
        with self.lock:
            cached = self.models.copy()
            fresh = time.time() - self.models_updated_at < 300
        if fresh:
            return cached
        result = query_app_server([('model/list', {'limit': 100, 'includeHidden': False})])[0]
        models = []
        for item in result.get('data', []):
            model_id = item.get('id')
            efforts = [value.get('reasoningEffort') for value in item.get('supportedReasoningEfforts', [])]
            if isinstance(model_id, str) and model_id and (not item.get('hidden')):
                models.append({'id': model_id, 'name': item.get('displayName') or model_id, 'efforts': [x for x in efforts if isinstance(x, str)], 'default_effort': item.get('defaultReasoningEffort')})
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


def board_archived(task, archived_at):
    """Archived in the board until the session finishes a turn after the archive.

    A running session can be archived too and stays hidden while it works; once
    it has completed with activity newer than the archive, it has news to read.
    """
    if not isinstance(archived_at, (int, float)):
        return False
    return task.get('status') == 'running' or task.get('last_activity_at', task.get('updated_at', 0)) <= archived_at
