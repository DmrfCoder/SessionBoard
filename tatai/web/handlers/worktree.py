"""Worktree HTTP endpoints and session admission shared by the host launchers."""
from functools import lru_cache
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import uuid

import project_groups
import session_hosts

from scripts import claude_launch
from tatai import paths
from tatai.core import teams, worktree, worktree_guard, worktree_queue
from tatai.core.followup_state import session_busy
from tatai.core.uploads import draft_images
from tatai.hosts.antigravity.state import antigravity_launches, get_antigravity_transport_mode
from tatai.storage.stores import WorktreeStore

_LOG = logging.getLogger(__name__)
_PREFERENCES = {'wait_main': 'wait_main', 'use_worktree': 'worktree', 'direct_main': 'direct'}
_LIVE_CHECKOUT = {'creating', 'active', 'ready_to_merge', 'merged', 'abandoned'}


class WorktreeRequestError(ValueError):
    def __init__(self, message, status=400, **fields):
        super().__init__(message)
        self.status = status
        self.body = {'ok': False, 'error': message, **fields}


def worktree_store(board):
    store = vars(board).get('worktree_store') if hasattr(board, '__dict__') else None
    return store if isinstance(store, WorktreeStore) else WorktreeStore(paths.DATA_DIR)


def public_waiter(row):
    if not row:
        return None
    public = {key: value for key, value in row.items() if key != 'payload'}
    if sid := row['payload'].get('bound_session_id'):
        public['launched_session_id'] = sid
    return public


def _peer(task):
    return {key: task[key] for key in ('session_id', 'title', 'status', 'provider', 'cwd') if key in task}


@lru_cache(maxsize=1024)
def _external_record(cwd, stamp, data_dir):
    return worktree.inspect_external_worktree(cwd, data_dir=data_dir)


def _external_checkout(cwd, data_dir):
    if not cwd:
        return None
    # Probe only linked checkouts. The administrative HEAD timestamp invalidates
    # the cached branch on a switch or detached checkout.
    try:
        for folder in (Path(cwd), *Path(cwd).parents):
            marker = folder / '.git'
            if marker.is_dir():
                return None
            if marker.is_file():
                gitdir = marker.read_text(errors='replace').strip().removeprefix('gitdir:').strip()
                head = folder / gitdir / 'HEAD'
                stat = head.stat()
                return _external_record(str(folder), (stat.st_mtime_ns, stat.st_ino), data_dir)
    except (OSError, ValueError, worktree.WorktreeError):
        pass
    return None


def _bound_records(store):
    records = store.list_worktrees()
    by_id = {record['session_id']: record for record in records}
    by_path = {record['worktree_path']: record for record in records if record['status'] in _LIVE_CHECKOUT}
    for record in records:
        bound = record['meta'].get('bound_session_id')
        if bound:
            by_id[bound] = record
    return by_id, by_path


def _checkout_for(task, by_id, by_path, data_dir, *, external=True):
    cwd = task.get('cwd')
    record = by_id.get(task.get('session_id')) or by_path.get(cwd)
    if record is None and external:
        return _external_checkout(cwd, data_dir)
    return record


def bound_worktree(board, *session_ids, launch_id=None, native_id=None, include_inactive=False):
    """Resolve a checkout through board, launch or hidden team worker identity."""
    ids = [sid for sid in session_ids if sid]
    if isinstance(native_id, str) and native_id:
        ids.append(native_id)
        if session_hosts.ANTIGRAVITY_ID.fullmatch(native_id):
            ids.append(session_hosts.canonical('antigravity', native_id))
    if launch_id:
        with board.lock:
            launch = antigravity_launches(board).get(launch_id) or {}
            ids.extend(sid for sid in (launch_id, launch.get('session_id'), launch.get('team_root_session_id')) if sid)
    if not ids:
        return None
    ids.extend(root for sid in tuple(ids) if (root := teams.root_for_worker_session(sid)))
    with board.lock:
        tasks = []
        for sid in ids:
            if sid in board.sessions:
                task = dict(board.sessions[sid])
                task['session_id'] = task.get('session_id') or sid
                tasks.append(task)
    store = worktree_store(board)
    try:
        by_id, by_path = _bound_records(store)
    except sqlite3.DatabaseError as exc:
        # Let ordinary file previews use their existing scope when there are no
        # managed checkouts. Launches and hook enforcement still require the store.
        if include_inactive or launch_id or native_id or (Path(store.data_dir) / 'worktrees').exists():
            raise
        _LOG.warning('Worktree bindings unavailable: %s', exc)
        return None
    if not include_inactive:
        by_id = {sid: record for sid, record in by_id.items() if record['status'] in _LIVE_CHECKOUT}
    for sid in ids:
        if record := by_id.get(sid):
            return record
    for task in tasks:
        if record := _checkout_for(task, by_id, by_path, str(store.data_dir), external=False):
            return record
    return None


def _active_sessions(board):
    with board.lock:
        state = vars(board) if hasattr(board, '__dict__') else {}
        followups = state.get('followups')
        pending_cli = state.get('pending_cli_followups')
        if isinstance(followups, dict) and isinstance(pending_cli, dict):
            activity = board
        else:
            activity = SimpleNamespace(
                sessions=board.sessions,
                followups=followups if isinstance(followups, dict) else {},
                pending_cli_followups=pending_cli if isinstance(pending_cli, dict) else {},
            )
        return [
            _peer(dict(task, session_id=task.get('session_id') or sid))
            for sid, task in board.sessions.items()
            if task.get('status') != 'waiting_main'
            and (task.get('worktree_wait') or {}).get('status') != 'waiting'
            and not task.get('is_team_worker')
            and not teams.root_for_worker_session(sid)
            and session_busy(activity, sid)
        ]


def _main_sessions(active, store, *, by_id=None, by_path=None):
    if by_id is None:
        by_id, by_path = _bound_records(store)
    result = {}
    for task in active:
        cwd = task.get('cwd')
        if not cwd or _checkout_for(task, by_id, by_path, str(store.data_dir)):
            continue
        root = project_groups._git_root(os.path.realpath(cwd))
        if root:
            result.setdefault(root, []).append(task)
    return result


def active_main_sessions(board, repo_root):
    return _main_sessions(_active_sessions(board), worktree_store(board)).get(repo_root, [])


def annotate_sessions(board, sessions):
    store = worktree_store(board)
    by_id, by_path = _bound_records(store)
    waiters = {}
    for waiter in store.list_waiters():
        waiters[waiter['payload'].get('bound_session_id') or waiter['session_id']] = public_waiter(waiter)
    main = _main_sessions(_active_sessions(board), store, by_id=by_id, by_path=by_path)
    for task in sessions:
        sid = task['session_id']
        task.pop('_worktree_wait_placeholder', None)
        record = _checkout_for(task, by_id, by_path, str(store.data_dir))
        if record and record.get('managed_by_tower') and record['status'] in _LIVE_CHECKOUT:
            task['cwd'] = record['worktree_path']
        task.update(worktree=record, worktree_wait=waiters.get(sid), main_concurrency_warning=None)
        cwd = task.get('cwd')
        if cwd and not record:
            root = project_groups._git_root(os.path.realpath(cwd))
            group = main.get(root, ())
            if any(peer['session_id'] == sid for peer in group) and len(group) > 1:
                peers = [peer for peer in group if peer['session_id'] != sid]
                task['main_concurrency_warning'] = {'repo_root': root, 'peer_count': len(peers), 'peers': peers}


def _host_support(host, channel=None, uses_claude=False):
    if host == 'antigravity':
        mode = 'antigravity_app_guard' if (channel or get_antigravity_transport_mode()) == 'app' else 'antigravity_acp'
    elif host in {'codex', 'team', 'claude'}:
        mode = 'claude_explicit_trust' if host == 'claude' or uses_claude else 'native'
    else:
        return {'supported': False, 'mode': 'unsupported', 'reason': 'TRAE 仅支持观测在 IDE 中打开的 Worktree' if host == 'trae' else '宿主不支持隔离会话'}
    return {'supported': True, 'mode': mode, 'reason': None}


def _optional_text(payload, key):
    value = payload.get(key)
    if value is not None and (not isinstance(value, str) or not value.strip() or '\x00' in value):
        raise WorktreeRequestError(f'无效的 {key}')
    return value


def _preflight(board, cwd, host, base_ref=None, *, channel=None, uses_claude=False):
    store = worktree_store(board)
    active = _active_sessions(board)
    # The core recognises managed checkouts even when their desktop reports the
    # original directory. Supply the effective cwd for host-assigned board IDs.
    by_id, by_path = _bound_records(store)
    for session in active:
        record = _checkout_for(session, by_id, by_path, str(store.data_dir), external=False)
        if record and record['status'] in _LIVE_CHECKOUT:
            session['cwd'] = record['worktree_path']
        session['status'] = 'running'
    result = worktree.preflight_worktree(cwd, base_ref=base_ref, active_sessions=active, store=store)
    support = _host_support(host, channel, uses_claude)
    result['default_enable_worktree'] &= support['supported']
    root = result.get('repo_root')
    branches = worktree._output(root, 'for-each-ref', '--format=%(refname:lstrip=2)', 'refs/heads').splitlines() if root else []
    return {**result, 'ok': True, 'host_support': support, 'branches': branches,
            'quota_bytes': worktree.DEFAULT_THRESHOLDS['max_total_quota_bytes']}


def _disk_gate(preflight, confirmed):
    if (preflight.get('force_confirm_low_disk') or preflight.get('needs_disk_confirm')) and confirmed is not True:
        raise WorktreeRequestError(
            '请确认 Worktree 的磁盘占用', 409,
            code='worktree_disk_confirm_required', preflight=preflight,
        )


def _trust_gate(uses_claude, trusted):
    if uses_claude and trusted is not True:
        raise WorktreeRequestError(
            '请授权 Claude 信任本次新建的 Worktree 目录', 409,
            code='claude_worktree_trust_required',
        )


def _wait_session(board, waiter, status=None):
    sid = waiter['session_id']
    now = time.time()
    with board.lock:
        old = board.sessions.get(sid) or {}
        board.sessions[sid] = {
            **old, 'session_id': sid, 'title': waiter['title'],
            'provider': waiter['payload']['provider'],
            'cwd': waiter['payload']['cwd'], 'project_name': Path(waiter['repo_root']).name,
            'created_at': waiter['created_at'], 'updated_at': now, 'last_activity_at': now,
            'status': status or ('completed' if waiter['status'] in {'cancelled', 'failed'} else 'waiting_main'),
            'worktree_wait': public_waiter(waiter), 'created_by_board': True,
            'last_error': waiter.get('error_message'), '_worktree_wait_placeholder': True,
        }
        if waiter['status'] in {'cancelled', 'failed'}:
            board.sessions[sid]['completed_at'] = now


def restore_worktree_waiters(board):
    for waiter in worktree_store(board).list_waiters():
        if not waiter['payload'].get('bound_session_id'):
            if waiter['status'] in {'waiting', 'dispatching', 'failed', 'cancelled'}:
                _wait_session(board, waiter)
            elif waiter['status'] in {'dispatched', 'promoted'}:
                _wait_session(board, waiter, 'running')
                record = worktree_store(board).get_worktree(waiter['session_id'])
                if record:
                    board.sessions[waiter['session_id']]['cwd'] = record['worktree_path']


def settle_waiter(board, waiter, sid=None):
    from tatai.web.routes import _notify_board_changed

    store = worktree_store(board)
    reservation = waiter['session_id']
    if sid:
        with board.lock:
            current = store.get_waiter(reservation)
            if not current or current['payload'].get('bound_session_id') == sid:
                return False
            bound = store.update_waiter(reservation, payload={**current['payload'], 'bound_session_id': sid})
            if sid != reservation:
                board.sessions.pop(reservation, None)
            target = board.sessions.get(sid)
            if target is not None:
                target['worktree_wait'] = public_waiter(bound)
    else:
        shutil.rmtree(store.data_dir / 'worktree-wait-uploads' / reservation, ignore_errors=True)
        _wait_session(board, waiter)
    _notify_board_changed(board)
    return True


def rollback_worktree(board, record):
    """Release an unused checkout while retaining any changes a host already wrote."""
    store = worktree_store(board)
    if not store.get_worktree(record['session_id']):
        return
    result = worktree.remove_worktree(record, store=store)
    if not result['ok']:
        _LOG.warning('Worktree launch rollback %s: %s', record['session_id'], result.get('error'))
        return
    if record['host'] != 'claude' and record['meta'].get('claude_trusted'):
        claude_launch.revoke_trusted_folder(record['worktree_path'])
    store.delete_worktree(record['session_id'])


def bind_worktree(board, record, sid):
    if not record or not sid:
        return False
    store = worktree_store(board)
    current = store.get_worktree(record['session_id'])
    if current and current['meta'].get('bound_session_id') != sid:
        return store.update_worktree(current['session_id'], meta={**current['meta'], 'bound_session_id': sid}) is not None
    return False


def finish_antigravity_launch(board, launch_id, sid=None, error=None):
    """Finish a launch whose host UUID can arrive after the create response."""
    from tatai.web.routes import _notify_board_changed

    if not launch_id or not (sid or error):
        return False
    with board.lock:
        info = antigravity_launches(board).get(launch_id) or {}
        reservation = info.get('worktree_reservation_id')
        if (sid and info.get('worktree_finalized_sid') == sid) or info.get('worktree_launch_error'):
            return False
    if not reservation:
        return False
    store = worktree_store(board)
    record = store.get_worktree(reservation)
    waiter = store.get_waiter(reservation)
    if sid:
        changed = bind_worktree(board, record, sid)
        notified = settle_waiter(board, waiter, sid) if waiter else False
        with board.lock:
            info['worktree_finalized_sid'] = sid
        if changed and not notified:
            _notify_board_changed(board)
            notified = True
        return notified
    elif not info.get('session_id') and not (waiter and waiter['payload'].get('bound_session_id')):
        try:
            if record:
                rollback_worktree(board, record)
        finally:
            if waiter:
                failed = store.update_waiter(reservation, status='failed', error_message=error)
                if failed:
                    settle_waiter(board, failed)
        with board.lock:
            info['worktree_launch_error'] = error
    return False


def recover_antigravity_launch(board, request_id):
    # The request marker can outlive the in-memory Sidecar registration on restart.
    if not request_id or not request_id.startswith('launch_') or len(request_id) != 39:
        return None
    try:
        launch_id = str(uuid.UUID(hex=request_id[7:]))
    except ValueError:
        return None
    store = worktree_store(board)
    record = store.get_worktree(launch_id)
    waiter = store.get_waiter(launch_id)
    valid_record = record and record['host'] == 'antigravity' and record['channel'] == 'app'
    valid_waiter = waiter and waiter['host'] == 'antigravity' and waiter['status'] in {'dispatching', 'dispatched', 'promoted'}
    if not (valid_record or valid_waiter):
        return None
    if valid_record and record['status'] not in _LIVE_CHECKOUT:
        # Keep the direct record available to PreToolUse even if the checkout disappeared.
        return launch_id
    launch = {
        'worktree_reservation_id': launch_id, 'launch_req_id': request_id, 'transport': 'app_sidecar',
        'session_id': (record or {}).get('meta', {}).get('bound_session_id') or
                      (waiter or {}).get('payload', {}).get('bound_session_id'),
        'cwd': record['worktree_path'] if valid_record else waiter['payload']['cwd'],
        'title': waiter['title'] if waiter else record['meta'].get('title'),
    }
    with board.lock:
        antigravity_launches(board).setdefault(launch_id, launch)
    return launch_id


def reconcile_pending_antigravity_launches(board):
    with board.lock:
        pending = [
            (launch_id, info.get('session_id'), info.get('runner'))
            for launch_id, info in antigravity_launches(board).items()
            if info.get('worktree_reservation_id') and not info.get('worktree_launch_error')
            and (info.get('session_id') is None or info.get('session_id') != info.get('worktree_finalized_sid'))
        ]
    for launch_id, sid, runner in pending:
        if sid:
            finish_antigravity_launch(board, launch_id, sid=sid)
        elif runner and runner.completed and not runner.native_session_id:
            finish_antigravity_launch(
                board, launch_id, error=runner.stream_error or 'Antigravity 未返回会话 ID',
            )


class WorktreeLaunch:
    """One host launch, optionally using a durable worktree or queue reservation."""

    def __init__(self, board, payload, *, waiter=None):
        self.board = board
        self.store = worktree_store(board)
        self.payload = dict(payload)
        self.waiter = waiter
        self.reservation_id = waiter['session_id'] if waiter else str(uuid.uuid4())
        self.record = None
        self.response = None

    def respond(self, code, body):
        self.response = code, body

    @property
    def upload_dir(self):
        return self.store.data_dir / 'worktree-wait-uploads' / self.reservation_id

    def images(self, payload):
        if not self.waiter:
            return draft_images(payload.get('draftId'), payload.get('image_ids'))
        images = [self.upload_dir / name for name in self.waiter['payload'].get('image_names', ())]
        if any(not path.is_file() for path in images):
            raise ValueError('排队任务的图片已失效')
        return images

    def bind(self, sid):
        return bind_worktree(self.board, self.record, sid)

    def prepare(self, cwd, host, title, *, channel=None, uses_claude=False,
                can_launch_main=True, provider=None):
        mode = self.payload.get('worktree_mode', 'direct')
        base_ref = _optional_text(self.payload, 'worktree_base_ref')
        preference = self.payload.get('worktree_remember_pref')
        remember_choice = preference is True
        if isinstance(preference, bool):
            preference = None
        if preference is not None and (not isinstance(preference, str) or preference not in _PREFERENCES):
            raise WorktreeRequestError('无效的 Worktree 仓库偏好')
        if mode == 'direct' and not (preference or remember_choice):
            if not can_launch_main:
                raise WorktreeRequestError('请先授权 Claude 信任主目录')
            if self.waiter:
                if worktree.resolve_repo_root(cwd) != self.waiter['repo_root']:
                    raise WorktreeRequestError('排队期间项目目录已变化')
                return self.waiter['payload']['cwd']
            return cwd
        preflight = _preflight(self.board, cwd, host, base_ref, channel=channel, uses_claude=uses_claude)
        root = preflight.get('repo_root')
        if self.waiter and root != self.waiter['repo_root']:
            raise WorktreeRequestError('排队期间项目目录已变化')
        if mode == 'auto':
            if preflight['default_enable_worktree']:
                remembered = preflight.get('repo_preference')
                mode = _PREFERENCES.get(remembered, 'worktree')
                if preflight.get('force_confirm_low_disk'):
                    _disk_gate(preflight, self.payload.get('worktree_confirm_disk'))
            else:
                mode = 'direct'
        if remember_choice:
            preference = next(key for key, choice in _PREFERENCES.items() if choice == mode)
        if mode in {'direct', 'wait_main'} and not can_launch_main:
            raise WorktreeRequestError('请先授权 Claude 信任主目录')
        if mode == 'direct':
            if root and preference:
                self.store.set_repo_preference(root, preference)
            return cwd
        if not preflight['host_support']['supported']:
            raise WorktreeRequestError(preflight['host_support']['reason'])
        if not root:
            raise WorktreeRequestError('所选目录不属于 Git 仓库')
        if mode == 'wait_main':
            if worktree._checkout_roots(cwd)[1] != root:
                raise WorktreeRequestError('请从主仓目录发起等待主目录的任务')
            self.enqueue(cwd, root, host, title, provider or host, uses_claude, preflight, preference)
            return None
        _disk_gate(preflight, self.payload.get('worktree_confirm_disk'))
        _trust_gate(uses_claude, self.payload.get('claude_trust_worktree'))
        result = worktree.create_worktree(
            root, session_id=self.reservation_id, title=title, host=host, channel=channel,
            base_ref=preflight['base_commit'], store=self.store,
            meta={'claude_trusted': uses_claude, 'title': title},
        )
        if not result.pop('ok'):
            raise WorktreeRequestError(result['error'], 409)
        self.record = result
        requested_ref = preflight['base_ref']
        selected_branch = requested_ref.removeprefix('refs/heads/')
        meta = {**result['meta'], 'default_target_branch':
                selected_branch if selected_branch in preflight['branches'] else preflight['current_branch']}
        self.record = self.store.update_worktree(self.reservation_id, base_ref=requested_ref, meta=meta) or result
        if uses_claude:
            claude_launch.ensure_trusted_folder(result['worktree_path'])
        if preference:
            self.store.set_repo_preference(root, preference)
        return result['worktree_path']

    def enqueue(self, cwd, root, host, title, provider, uses_claude, preflight, preference):
        from tatai.web.routes import _notify_board_changed

        request = dict(self.payload)
        if request.get('folderPath') is not None:
            request.update(folderPath=cwd, newFolder=None)
        images = self.images(request)
        try:
            if images:
                self.upload_dir.mkdir(mode=0o700, parents=True)
                for path in images:
                    shutil.copyfile(path, self.upload_dir / path.name)
            waiter = worktree_queue.enqueue_waiter(
                self.store, session_id=self.reservation_id, repo_root=root, host=host, title=title,
                payload={'request': request, 'cwd': cwd, 'uses_claude': uses_claude,
                         'provider': provider, 'image_names': [path.name for path in images]},
                waiting_for=preflight['active_main_sessions'],
            )
        except Exception:
            shutil.rmtree(self.upload_dir, ignore_errors=True)
            raise
        _wait_session(self.board, waiter)
        _notify_board_changed(self.board)
        if preference:
            self.store.set_repo_preference(root, preference)
        self.respond(202, {'ok': True, 'session_id': self.reservation_id, 'threadId': self.reservation_id,
                           'hostId': 'local' if host == 'codex' else host, 'queued': True,
                           'worktree_wait': public_waiter(waiter)})

    def run(self, handler):
        from tatai.web.routes import _notify_board_changed, _with_session_summary

        try:
            handler.launch_thread(self.payload, launch=self)
        except WorktreeRequestError as exc:
            self.respond(exc.status, exc.body)
        except (ValueError, worktree.WorktreeError) as exc:
            self.respond(400, {'ok': False, 'error': str(exc)[:300]})
        except Exception:
            _LOG.exception('Worktree session launch failed')
            self.respond(503, {'ok': False, 'error': '会话启动失败'})
        code, body = self.response or (503, {'ok': False, 'error': '会话启动未返回结果'})
        sid = body.get('threadId')
        if code >= 400:
            if self.record:
                try:
                    rollback_worktree(self.board, self.record)
                except (OSError, sqlite3.Error, worktree.WorktreeError):
                    _LOG.exception('Rollback failed for Worktree %s', self.reservation_id)
        elif sid:
            changed = self.bind(sid)
            notified = settle_waiter(self.board, self.waiter, sid) if self.waiter else False
            if changed and not notified:
                _notify_board_changed(self.board)
            if code in (201, 202):
                _with_session_summary(handler, body, server=self.board)
        return code, body


def launch_waiter(board, waiter, *, promote=None):
    request = dict(waiter['payload']['request'])
    request.pop('worktree_remember_pref', None)
    request.update(promote or {}, worktree_mode='worktree' if promote is not None else 'direct')
    launch = WorktreeLaunch(board, request, waiter=waiter)
    # The claim remains held in SQLite until a real session or a pending host
    # launch is visible. The placeholder covers the latter case.
    if promote is None:
        _wait_session(board, waiter, 'running')
    from tatai.web.handlers.antigravity import AntigravityHandlers
    from tatai.web.handlers.claude import ClaudeHandlers
    from tatai.web.handlers.codex import CodexHandlers
    from tatai.web.handlers.teams import TeamHandlers

    class QueuedSessionLauncher(CodexHandlers, ClaudeHandlers, AntigravityHandlers, TeamHandlers):
        server = board

    code, body = launch.run(QueuedSessionLauncher())
    if code >= 400:
        return {**body, 'ok': False}
    if body.get('pending'):
        # A callback may have bound the real session while returning the response.
        current = worktree_store(board).get_waiter(waiter['session_id'])
        if current and not current['payload'].get('bound_session_id'):
            with board.lock:
                placeholder = board.sessions.get(waiter['session_id'])
                if placeholder and launch.record:
                    placeholder.update(cwd=launch.record['worktree_path'], status='running')
    return {**body, 'ok': True}


def _payload(handler):
    result = handler.read_browser_json(16 * 1024)
    if not isinstance(result, dict):
        raise WorktreeRequestError('请求内容必须为对象')
    return result


def _send(handler, action):
    try:
        code, body = action()
    except PermissionError:
        code, body = 403, {'ok': False, 'error': 'origin'}
    except WorktreeRequestError as exc:
        code, body = exc.status, exc.body
    except (ValueError, worktree.WorktreeError) as exc:
        code, body = 400, {'ok': False, 'error': str(exc)[:300]}
    except (OSError, sqlite3.Error):
        _LOG.exception('Worktree request failed')
        code, body = 503, {'ok': False, 'error': '暂时无法读取或保存 Worktree 数据'}
    handler.send_json(code, body)


def post_preflight(handler, path, match):
    def action():
        payload = _payload(handler)
        cwd = _optional_text(payload, 'cwd')
        host = _optional_text(payload, 'host') or 'codex'
        if not cwd or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise WorktreeRequestError('请选择有效的工作目录')
        return 200, _preflight(handler.server, cwd, host, _optional_text(payload, 'base_ref'))
    _send(handler, action)


def post_preference(handler, path, match):
    def action():
        payload = _payload(handler)
        repo = _optional_text(payload, 'repo_root')
        root = worktree.resolve_repo_root(repo) if repo and Path(repo).is_absolute() else None
        preference = payload.get('preference')
        if not root or preference is not None and (not isinstance(preference, str) or preference not in _PREFERENCES):
            raise WorktreeRequestError('无效的仓库或 Worktree 偏好')
        store = worktree_store(handler.server)
        if preference is None:
            store.delete_repo_preference(root)
        else:
            store.set_repo_preference(root, preference)
        return 200, {'ok': True, 'repo_root': root, 'preference': preference}
    _send(handler, action)


def get_worktrees(handler, path, match):
    def action():
        store = worktree_store(handler.server)
        return 200, {'ok': True, 'worktrees': store.list_worktrees(),
                     'waiters': [public_waiter(row) for row in worktree_queue.list_waiters(store)],
                     'managed_total_bytes': store.managed_total_bytes(),
                     'quota_bytes': worktree.DEFAULT_THRESHOLDS['max_total_quota_bytes'],
                     'max_total_quota_bytes': worktree.DEFAULT_THRESHOLDS['max_total_quota_bytes']}
    _send(handler, action)


def _session_record(board, sid, store):
    with board.lock:
        task = dict(board.sessions.get(sid) or {})
    by_id, by_path = _bound_records(store)
    return by_id.get(sid) or (_checkout_for(task, by_id, by_path, str(store.data_dir)) if task else None)


def get_session_worktree(handler, path, match):
    sid, operation = match.groups()

    def action():
        store = worktree_store(handler.server)
        record = _session_record(handler.server, sid, store)
        if operation == 'status':
            detail = None
            if record:
                if record.get('status') in {'cleaned', 'orphaned'}:
                    detail = {'status': record['status'], 'disk_bytes': 0}
                else:
                    detail = worktree.get_worktree_status(record)
                    detail['uncommitted_count'] = len(detail['uncommitted_files'])
                    detail['unmerged_count'] = len(detail['unmerged_commits'])
            waiter = store.get_waiter(sid)
            return 200, {'ok': True, 'worktree': record, 'status_detail': detail,
                         'worktree_wait': public_waiter(waiter)}
        if not record:
            raise WorktreeRequestError('未找到该会话的 Worktree', 404)
        file_path = parse_qs(urlsplit(handler.path).query).get('file', [None])[0]
        return 200, {'ok': True, 'base_ref': record.get('base_ref'),
                     **worktree.get_worktree_diff(record, file_path=file_path)}
    _send(handler, action)


def _queue_action(board, store, sid, operation, payload):
    waiter = store.get_waiter(sid)
    if not waiter or waiter['status'] != 'waiting':
        raise WorktreeRequestError('该会话已离开排队状态', 409)
    if operation == 'wait-cancel':
        outcome = worktree_queue.cancel_waiter(store, sid)
        if outcome:
            settle_waiter(board, outcome)
    else:
        trusted = payload.get('claude_trust_worktree')
        uses_claude = waiter['payload']['uses_claude']
        _trust_gate(uses_claude, trusted)
        base_ref = _optional_text(payload, 'base_ref') or waiter['payload']['request'].get('worktree_base_ref')
        preflight = _preflight(board, waiter['repo_root'], waiter['host'], base_ref, uses_claude=uses_claude)
        disk_confirmed = payload.get('worktree_confirm_disk')
        _disk_gate(preflight, disk_confirmed)
        launch_result = {}

        def launch(row):
            launch_result.update(launch_waiter(board, row, promote={
                'claude_trust_worktree': trusted, 'worktree_base_ref': base_ref,
                'worktree_confirm_disk': disk_confirmed,
            }))
            return launch_result

        outcome = worktree_queue.promote_waiter_to_worktree(store, sid, launch)
        if outcome and outcome['status'] == 'failed':
            if launch_result.get('code') in {'worktree_disk_confirm_required', 'claude_worktree_trust_required'}:
                outcome = store.update_waiter(
                    sid, expected_status='failed', status='waiting', started_at=None, error_message=None,
                ) or outcome
                _wait_session(board, outcome)
                board.bump_event_seq()
            else:
                settle_waiter(board, outcome)
            return 409, {**launch_result, 'ok': False, 'worktree_wait': public_waiter(outcome)}
        if outcome:
            outcome = store.get_waiter(sid)
            return 200, {**launch_result, 'ok': True, 'session_id': launch_result.get('threadId') or sid,
                         'worktree_wait': public_waiter(outcome)}
    if not outcome:
        raise WorktreeRequestError('该会话已离开排队状态', 409)
    return 200, {'ok': True, 'session_id': sid, 'worktree_wait': public_waiter(outcome)}


def post_session_worktree(handler, path, match):
    sid, operation = match.groups()
    board = handler.server

    def action():
        payload = _payload(handler)
        store = worktree_store(board)
        if operation.startswith('wait-'):
            return _queue_action(board, store, sid, operation, payload)
        record = _session_record(board, sid, store)
        if not record or not record['managed_by_tower']:
            raise WorktreeRequestError('此操作仅适用于看板托管的 Worktree')
        if operation == 'remove':
            args = {'force': payload.get('force') is True,
                    'delete_branch': payload.get('delete_branch', True) is True}
        else:
            args = {'target_branch': _optional_text(payload, 'target_branch'),
                    'mode': _optional_text(payload, 'mode') or 'auto'}
        peers = active_main_sessions(board, record['repo_root']) if operation != 'remove' else []
        if operation == 'merge-preview' or peers:
            preview = worktree.preview_merge(record, **args)
            preview['has_uncommitted'] = 'worktree_dirty' in preview['blockers']
            if peers and preview['target_checked_out_in_main']:
                preview['blockers'].append('main_checkout_busy')
                preview.update(can_merge=False, active_main_sessions=peers,
                               error='请等待主目录上的会话结束后再合并')
            if operation == 'merge-preview':
                return 200, {'ok': True, **preview}
            if 'main_checkout_busy' in preview['blockers']:
                return 409, {'ok': False, **preview}
        with board.lock:
            if session_busy(board, record['meta'].get('bound_session_id') or sid) or any(
                task.get('cwd') == record['worktree_path'] and session_busy(board, task['session_id'])
                for task in board.sessions.values()
            ):
                raise WorktreeRequestError('请等待会话结束后再操作 Worktree', 409, blockers=['worktree_session_running'])
        if operation == 'merge':
            result = worktree.merge_worktree(
                record, **args, store=store, commit_dirty=payload.get('commit_dirty') is True,
                commit_message=_optional_text(payload, 'commit_message'),
                cleanup_after=payload.get('cleanup_after', True) is True,
            )
        else:
            result = worktree.remove_worktree(record, **args, store=store)
        if operation == 'merge' and not result['ok']:
            result.setdefault('blockers', ['git_error'])
        if result['ok']:
            if (result['status'] == 'cleaned' and record['host'] != 'claude'
                    and record['meta'].get('claude_trusted')):
                try:
                    claude_launch.revoke_trusted_folder(record['worktree_path'])
                except OSError as exc:
                    result.setdefault('warnings', []).append(f'Claude 目录信任清理失败：{exc}')
            board.bump_event_seq()
        return (200 if result['ok'] else 409), result
    _send(handler, action)


def antigravity_worktree_prompt(prompt, record):
    if not record:
        return prompt
    return worktree_guard.inject_worktree_prompt_context(
        prompt, worktree_path=record['worktree_path'], repo_root=record['repo_root'],
        branch_name=record['branch_name'],
    )
