"""Durable checkpoints for individual Tower-managed CLI follow-ups."""
import logging
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import threading
import time
import uuid

import followup_outbox

from tatai import paths, storage
from tatai.core import teams
from tatai.core.observed import persist_observed
from tatai.core.transcripts import read_raw_host_transcript


INFLIGHT_CLI_TURNS_KV_KEY = 'inflight_cli_turns_v1'
CLI_RESTART_RESUME_DELAY = 4.0
CLI_RESTART_RESUME_MAX_AGE = 1800.0
CLI_RESTART_RESUME_MAX_ATTEMPTS = 3
CLI_RESTART_RECOVERY_WINDOW = 600.0
# A CLI started before the restart runs in its own session and outlives Tower. Wait for it to finish
# its turn instead of resuming beside it; stop it only after this long or once the turn is abandoned.
CLI_RESTART_PREVIOUS_WAIT_MAX = 900.0
CLI_RESTART_PREVIOUS_TERM_GRACE = 10.0
_PROVIDERS = {'claude', 'codex', 'antigravity'}
_ACTIVE = {'starting', 'running', 'launching', 'waiting_relay', 'waiting_session', 'needs_approval'}
_LOG = logging.getLogger(__name__)
_CODEX_CHANNEL_FIELDS = ('model_provider', 'codex_profile')


class CliRestartCancelled(RuntimeError):
    """The interrupted turn lost its reservation before the runner started."""


def board_boot_token(board) -> str:
    with board.lock:
        if not getattr(board, '_boot_token', None):
            board._boot_token = uuid.uuid4().hex
        return board._boot_token


def _process_identity(pid):
    """Return the start time of ``pid`` so a recycled pid is not mistaken for the original CLI."""
    try:
        result = subprocess.run(['ps', '-o', 'lstart=', '-p', str(int(pid))],
                                capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def previous_cli_process_alive(entry) -> bool:
    """True while the CLI process recorded in ``entry`` is still the same running process."""
    pid, identity = entry.get('cli_pid'), entry.get('cli_pid_started')
    if not isinstance(pid, int) or pid <= 0 or not identity:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return _process_identity(pid) == identity


def _terminate_previous_cli_process(entry) -> bool:
    if not previous_cli_process_alive(entry):
        return False
    pid = entry['cli_pid']
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    _LOG.warning('Stopped CLI process %s left running by a previous Tower boot', pid)

    def escalate():
        time.sleep(CLI_RESTART_PREVIOUS_TERM_GRACE)
        if previous_cli_process_alive(entry):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    threading.Thread(target=escalate, daemon=True, name='cli-restart-previous-kill').start()
    return True


def _reap_previous_cli_process(entry):
    """Stop an abandoned turn's surviving CLI without blocking the caller."""
    if entry.get('cli_pid'):
        threading.Thread(target=_terminate_previous_cli_process, args=(dict(entry),), daemon=True,
                         name='cli-restart-previous-reap').start()


def _pending(board):
    if not hasattr(board, '_pending_cli_restart_resumes'):
        board._pending_cli_restart_resumes = {}
    return board._pending_cli_restart_resumes


def _checkpoints(board):
    if not hasattr(board, '_inflight_cli_turns'):
        saved = storage.get_kv(paths.DATA_DIR, INFLIGHT_CLI_TURNS_KV_KEY, default={}) if (
            getattr(board, '_persist_queued', True)
        ) else {}
        board._inflight_cli_turns = saved if isinstance(saved, dict) else {}
    return board._inflight_cli_turns


def _save(board, payload):
    if getattr(board, '_persist_queued', True):
        if payload:
            storage.set_kv(paths.DATA_DIR, INFLIGHT_CLI_TURNS_KV_KEY, payload)
        else:
            storage.delete_kv(paths.DATA_DIR, INFLIGHT_CLI_TURNS_KV_KEY)
    board._inflight_cli_turns = payload


def _eligible(board, sid, task, entry):
    from tatai.core.worktree_integrator import integrator_parent

    return (
        task is not None and entry.get('provider') in _PROVIDERS
        and entry.get('stage') != 'restating' and entry.get('guest_tool_policy') != 'owner_approval'
        and entry.get('internal_worktree_task') not in {'post_deploy_report', 'deploy_restart_resume'}
        and not (task.get('is_team_worker') or task.get('integrator')
                 or teams.is_team_session(sid) or teams.root_for_worker_session(sid) or integrator_parent(board, sid))
    )


def _manually_stopped(task):
    return task.get('last_event') == 'board_stopped' or task.get('manual_stop_active')


def _newer_host_turn(task, entry):
    turn_id = task.get('turn_id')
    previous_id = entry.get('turn_id')
    started = task.get('turn_started_at') or task.get('prompt_at')
    return bool(turn_id and previous_id and turn_id != previous_id
                and isinstance(started, (int, float)) and started > entry['started_at'])


def prepare_inflight_cli_turn(board, sid, **entry):
    """Snapshot the stitched host transcript before a launcher can bind a new fork."""
    with board.lock:
        needed = _eligible(board, sid, board.sessions.get(sid), entry)
    if needed:
        entry['baseline_msg_count'] = len(_messages(board, sid))
    return entry


def record_inflight_cli_turn(board, session_id, entry):
    with board.lock:
        task = board.sessions.get(session_id)
        parent_id = entry.get('_restart_parent_request_id')
        if not _eligible(board, session_id, task, entry):
            if parent_id:
                raise CliRestartCancelled()
            return
        saved = _checkpoints(board)
        parent = saved.get(session_id) if parent_id else None
        if parent_id:
            pending = _pending(board).get(session_id)
            state = board.followups.get(session_id) or {}
            if (not parent or parent.get('request_id') != parent_id or not pending or _manually_stopped(task)
                    or state.get('client_request_id') != entry.get('request_id')
                    or pending.get('resume_request_id') != entry.get('request_id')):
                raise CliRestartCancelled()
        checkpoint = {key: entry.get(key) for key in (
            'provider', 'request_id', 'turn_id', 'clean_prompt', 'raw_prompt', 'model', 'effort',
            'guest_tool_policy', 'internal_worktree_task', 'stage',
        )}
        if entry['provider'] == 'codex':
            checkpoint.update({key: entry[key] for key in _CODEX_CHANNEL_FIELDS if entry.get(key)})
        checkpoint.update(
            session_id=session_id,
            cwd=str(entry['cwd']) if entry.get('cwd') else None,
            image_paths=[str(path) for path in entry.get('image_paths') or ()],
            read_only=bool(entry.get('read_only')),
            workflow_read_only=bool(entry.get('workflow_read_only')),
            baseline_msg_count=entry.get('baseline_msg_count', 0),
            started_at=(parent or {}).get('started_at', entry.get('started_at', time.time())),
            boot_token=board_boot_token(board),
            restart_attempts=(parent or {}).get('restart_attempts', entry.get('restart_attempts', 0)),
            recovery_attempts=list(entry.get('_restart_recovery_attempts') or entry.get('recovery_attempts') or ()),
        )
        _save(board, {**saved, session_id: checkpoint})
        _pending(board).pop(session_id, None)


def record_inflight_cli_process(board, session_id, request_id, pid):
    """Remember the CLI pid of a checkpointed turn; the runner calls this right after spawning."""
    identity = _process_identity(pid)
    if not identity:
        return
    with board.lock:
        saved = _checkpoints(board)
        entry = saved.get(session_id)
        if entry and entry.get('request_id') == request_id:
            _save(board, {**saved, session_id: dict(entry, cli_pid=pid, cli_pid_started=identity)})


def update_inflight_cli_turn_id(board, session_id, request_id, turn_id):
    with board.lock:
        saved = _checkpoints(board)
        entry = saved.get(session_id)
        if entry and entry.get('request_id') == request_id and entry.get('turn_id') != turn_id:
            _save(board, {**saved, session_id: dict(entry, turn_id=turn_id)})


def clear_inflight_cli_turn(board, session_id, *, request_id=None):
    with board.lock:
        saved = _checkpoints(board)
        entry = saved.get(session_id)
        if entry is not None and (request_id is None or entry.get('request_id') == request_id):
            _save(board, {sid: value for sid, value in saved.items() if sid != session_id})
        pending = _pending(board).get(session_id)
        if pending and (request_id is None or request_id == pending.get('request_id')):
            _pending(board).pop(session_id)


def has_pending_cli_restart_resume(board, session_id) -> bool:
    with board.lock:
        return session_id in getattr(board, '_pending_cli_restart_resumes', {})


def stop_pending_cli_restart_resume(board, session_id):
    """Cancel a pending restart under the same admission lock as its runner."""
    with board.lock:
        pending = _pending(board).get(session_id)
        task = board.sessions.get(session_id)
        if not pending or task is None:
            return False
        state = board.followups.get(session_id) or {}
        if state.get('status') in _ACTIVE and state.get('client_request_id') != pending.get('resume_request_id'):
            clear_inflight_cli_turn(board, session_id, request_id=pending['request_id'])
            _reap_previous_cli_process(pending)
            return False
        clear_inflight_cli_turn(board, session_id)
        _reap_previous_cli_process(pending)
        _settle_task(task, 'board_stopped', time.time(), force=True)
        if pending.get('resume_request_id') and state.get('client_request_id') == pending['resume_request_id']:
            board.followups.pop(session_id)
        followup_outbox.sync_from_followup(session_id, pending['request_id'], status='failed', stopped=True)
    return True


def _messages(board, session_id):
    return read_raw_host_transcript(board, session_id).get('messages') or []


def _after_latest_prompt(messages, entry):
    baseline = entry.get('baseline_msg_count') or 0
    for i in range(len(messages) - 1, baseline - 1, -1):
        if messages[i].get('role') == 'user':
            return messages[i + 1:]
    return None


def _transcript_already_finished(board, session_id, entry, *, messages=None) -> bool:
    if messages is None:
        messages = _messages(board, session_id)
    tail = _after_latest_prompt(messages, entry)
    if not tail:
        return False
    last = tail[-1]
    return is_terminal_cli_reply(last, entry.get('provider')) and bool(
        str(last.get('text') or '').strip() or last.get('images') or last.get('inline_images')
    )


def is_terminal_cli_reply(message, provider):
    phases = ('final_answer',) if provider == 'codex' else ('final_answer', None, '')
    return (
        message.get('role') == 'assistant'
        and not message.get('tool_only') and not message.get('tool_steps')
        and message.get('phase') in phases
    )


def clear_previous_cli_turn_result(task):
    task.pop('last_error', None)
    task.pop('completed_at', None)
    if task.get('last_event') in {
        'board_stopped', 'stopped_by_board', 'orphaned_cli_turn', 'host_exited',
        'host_idle_timeout', 'host_idle_verified', 'restart_resume_failed',
    }:
        task.pop('last_event', None)


def _user_prompt_already_landed(board, session_id, entry, *, messages=None) -> bool:
    if messages is None:
        messages = _messages(board, session_id)
    return _after_latest_prompt(messages, entry) is not None


def _recent_attempts(entry, now):
    return [at for at in entry.get('recovery_attempts') or ()
            if isinstance(at, (int, float)) and 0 <= now - at < CLI_RESTART_RECOVERY_WINDOW]


def _expired(entry, now):
    started = entry.get('started_at')
    return not isinstance(started, (int, float)) or now - started > CLI_RESTART_RESUME_MAX_AGE


def _settle_task(task, event, now, *, error=None, force=False):
    if task.get('status') == 'running' or force:
        task.update(status='completed', status_pending=False, needs_input=False,
                    last_event=event, updated_at=now, completed_at=now)
        task.pop('turn_started_at', None)
    if error:
        task['last_error'] = error
    else:
        task.pop('last_error', None)


def _retire_outbox(sid, request_id):
    receipt = followup_outbox.request_status(sid, request_id)
    if receipt and not receipt['landed']:
        followup_outbox.update_state(request_id, sid, state='canceled')
        followup_outbox.dismiss(sid, request_id)


def _discard(board, sid, entry, *, finished=False, error=None):
    _reap_previous_cli_process(entry)
    if error:
        followup_outbox.sync_from_followup(sid, entry['request_id'], status='failed', error=error)
    elif finished:
        _retire_outbox(sid, entry['request_id'])
    clear_inflight_cli_turn(board, sid, request_id=entry.get('request_id'))
    task = board.sessions.get(sid)
    if task and (finished or error):
        _settle_task(task, 'restart_completed' if finished else 'restart_resume_failed', time.time(), error=error)
        after_release = getattr(board.lock, 'after_release', None)
        if callable(after_release):
            after_release(persist_observed, board)
        else:
            persist_observed(board)


def reconcile_interrupted_cli_turns(board) -> int:
    from tatai.core.followup_state import pop_next_cli_followup

    now = time.time()
    boot = board_boot_token(board)
    with board.lock:
        entries = list(_checkpoints(board).items())
    registered = 0
    for sid, entry in entries:
        with board.lock:
            if not isinstance(entry, dict) or not entry.get('request_id'):
                _save(board, {key: value for key, value in _checkpoints(board).items() if key != sid})
                continue
            if entry.get('boot_token') == boot or sid in _pending(board):
                continue
            task = board.sessions.get(sid)
            if not _eligible(board, sid, task, entry):
                _discard(board, sid, entry)
                continue
            # The outbox queue is restored before this pass. A checkpoint is the
            # owner of this request, even if its queued placeholder survived.
            pop_next_cli_followup(board, sid, request_id=entry['request_id'])
            if _manually_stopped(task):
                followup_outbox.sync_from_followup(sid, entry['request_id'], status='failed', stopped=True)
                _discard(board, sid, entry)
                continue
            if _expired(entry, now) or len(_recent_attempts(entry, now)) >= CLI_RESTART_RESUME_MAX_ATTEMPTS:
                _discard(board, sid, entry, error='重启续跑已超过时限或次数上限，请重新发送。')
                continue
            if _newer_host_turn(task, entry):
                _retire_outbox(sid, entry['request_id'])
                _discard(board, sid, entry)
                continue
        # Host transcript readers take their own locks before acquiring board.lock.
        try:
            finished = _transcript_already_finished(board, sid, entry)
        except (OSError, sqlite3.Error):
            finished = False  # The due check will retry the read before sending.
        if finished and previous_cli_process_alive(entry):
            finished = False  # The surviving CLI is mid-turn; wait for it in the due check.
        with board.lock:
            if _checkpoints(board).get(sid) is not entry or sid in _pending(board):
                continue
            task = board.sessions.get(sid)
            if task is None or _manually_stopped(task) or _newer_host_turn(task, entry):
                _discard(board, sid, entry)
            elif finished:
                _discard(board, sid, entry, finished=True)
            else:
                _pending(board)[sid] = dict(entry, resume_at=now + CLI_RESTART_RESUME_DELAY)
                task['last_event'] = 'restart_resuming'
                task.pop('last_error', None)
                registered += 1
    return registered


def _resume_spec(entry, request_id, attempts, landed):
    clean = entry.get('clean_prompt') or ''
    prompt = (
        '【Tower 重启自动续跑】上一轮执行中途因 Tower 服务重启中断。请先核对当前工作区和对话中已完成的进展，'
        '不要重复已经做完的改动，直接继续完成上一轮原定目标并汇报结果。\n\n原任务摘要：' + clean
        if landed else entry.get('raw_prompt') or clean
    )
    return {
        **{key: entry.get(key) for key in (
            'provider', 'cwd', 'model', 'effort', 'read_only', 'workflow_read_only',
            'guest_tool_policy', 'internal_worktree_task', 'stage',
        )},
        **{key: entry[key] for key in _CODEX_CHANNEL_FIELDS if entry.get(key)},
        'request_id': request_id, 'clean_prompt': clean, 'prompt': prompt,
        'image_paths': [Path(path) for path in entry.get('image_paths') or ()],
        '_restart_recovery_attempts': attempts, '_restart_parent_request_id': entry['request_id'],
        '_restart_replay': not landed,
    }


def _still_due(board, sid, entry):
    if _pending(board).get(sid) is not entry or entry.get('resume_request_id'):
        return False
    task = board.sessions.get(sid)
    state = board.followups.get(sid) or {}
    if not _eligible(board, sid, task, entry):
        _discard(board, sid, entry)
        return False
    if (_manually_stopped(task) or _newer_host_turn(task, entry) or state.get('status') in _ACTIVE
            or state.get('confirmation_pending') or sid in getattr(board, '_dispatching_cli_followups', ())):
        _retire_outbox(sid, entry['request_id'])
        _discard(board, sid, entry)
        return False
    return True


def _launch_channel_bound_codex_restart(board, sid, spec):
    """Replay an interrupted Codex follow-up using its reserved channel and Worktree."""
    from tatai.core import dispatch, hook_protocol
    from tatai.hosts.codex.turns import launch_codex_followup
    from tatai.web.handlers.worktree import (
        arm_worktree_auto_merge, bound_worktree, is_operator_worktree_exempt, main_readonly_prompt, main_readonly_root,
        restore_cleaned_worktree_cwd, worktree_deploy_prompt, worktree_gc_admission,
    )

    with worktree_gc_admission(board, sid), dispatch._preserve_outbox_suppression(board, sid, spec):
        restore_cleaned_worktree_cwd(board, sid, read_only=bool(spec.get('read_only')))
        with board.lock:
            task = dict(board.sessions.get(sid) or {})
        if not task:
            raise CliRestartCancelled()
        request_id = spec['request_id']
        prompt = spec['prompt']
        replay = spec['_restart_replay']
        task_kind = spec.get('internal_worktree_task')
        continuation = task_kind == 'post_deploy_continue'
        operator_exempt = is_operator_worktree_exempt(
            board, sid, native_id=task.get('native_session_id'),
            role_id=spec.get('team_role_id') or task.get('team_role_id'),
        )
        readonly_root = None if operator_exempt else main_readonly_root(board, sid, task.get('native_session_id'))
        read_only = bool(readonly_root or spec.get('read_only') or spec.get('workflow_read_only')
                         or spec.get('guest_tool_policy') == 'readonly')
        internal = read_only or bool(task_kind and not continuation)
        record = bound_worktree(board, sid)
        if continuation and (not record or not record['managed_by_tower'] or readonly_root
                             or record['worktree_path'] == record['repo_root']):
            raise RuntimeError('原会话已无可用的隔离 Worktree')
        cwd = readonly_root or (record['worktree_path'] if record else spec.get('cwd') or task.get('cwd'))
        if replay:
            if old_tag := hook_protocol.extract_leading_request_id(prompt):
                prompt = prompt.replace(f'<session-board-request>{old_tag}</session-board-request>\n', '', 1)
        else:
            if readonly_root:
                prompt = main_readonly_prompt(prompt)
            allow_auto_deploy = not (internal or task.get('is_team_worker') or teams.root_for_worker_session(sid))
            prompt = worktree_deploy_prompt(prompt, record, board=board, allow_auto_deploy=allow_auto_deploy,
                                            session_id=sid, role_id=spec.get('team_role_id') or task.get('team_role_id'))
        with board.lock:
            parent = _checkpoints(board).get(sid) or {}
            state = board.followups.get(sid) or {}
            pending = _pending(board).get(sid) or {}
            if (parent.get('request_id') != spec['_restart_parent_request_id']
                    or pending.get('resume_request_id') != request_id
                    or state.get('client_request_id') != request_id
                    or _manually_stopped(board.sessions.get(sid) or {})):
                raise CliRestartCancelled()
            if record:
                arm_worktree_auto_merge(
                    board, sid, record=record, prompt=spec['clean_prompt'], internal=internal,
                    request_id=request_id, **({'continuation': True} if continuation else {}),
                )
        prompt = dispatch.cli_dispatch_prompt(board, 'codex', sid, prompt, request_id, force_request_tag=True)
        dispatch.register_followup_intent(board, sid, spec, prompt)
        return launch_codex_followup(
            board, sid, clean_prompt=spec['clean_prompt'], cwd=cwd, effort=spec.get('effort'),
            image_paths=spec['image_paths'], model=spec.get('model'), prompt=prompt, read_only=read_only,
            request_id=request_id, stage=spec.get('stage'), guest_tool_policy=spec.get('guest_tool_policy'),
            workflow_read_only=spec.get('workflow_read_only'), internal_worktree_task=task_kind,
            restart_recovery_attempts=spec['_restart_recovery_attempts'],
            restart_parent_request_id=spec['_restart_parent_request_id'],
            **{key: spec[key] for key in _CODEX_CHANNEL_FIELDS if spec.get(key)},
        )


def _wait_for_previous_cli(board, sid, entry) -> bool:
    """Defer the resume while the CLI started before the restart is still running.

    Its stdout no longer reaches Tower, but it keeps working and writing the host transcript.
    Resuming beside it would run the same turn twice in the same workspace.
    """
    if not previous_cli_process_alive(entry):
        return False
    now = time.time()
    with board.lock:
        if _pending(board).get(sid) is not entry:
            return True
        since = entry.setdefault('previous_cli_wait_since', now)
        started = entry.get('started_at') if isinstance(entry.get('started_at'), (int, float)) else now
        deadline = min(since + CLI_RESTART_PREVIOUS_WAIT_MAX,
                       started + CLI_RESTART_RESUME_MAX_AGE - 2 * CLI_RESTART_PREVIOUS_TERM_GRACE)
        if now < deadline:
            entry['resume_at'] = now + CLI_RESTART_RESUME_DELAY
            if task := board.sessions.get(sid):
                task['last_event'] = 'restart_resuming'
            return True
        entry['resume_at'] = now + CLI_RESTART_PREVIOUS_TERM_GRACE + CLI_RESTART_RESUME_DELAY
    _terminate_previous_cli_process(entry)
    return True


def dispatch_due_cli_restart_resumes(board) -> int:
    from tatai.core import dispatch, team_orchestrator

    with board.lock:
        now = time.time()
        due = [(sid, entry) for sid, entry in _pending(board).items() if now >= entry['resume_at']]
    dispatched = 0
    for sid, entry in due:
        with board.lock:
            if not _still_due(board, sid, entry):
                continue
            if _expired(entry, now):
                _discard(board, sid, entry, error='重启续跑已超过时限，请重新发送。')
                continue
        if _wait_for_previous_cli(board, sid, entry):
            continue
        try:
            messages = _messages(board, sid)
        except (OSError, sqlite3.Error):
            with board.lock:
                entry['resume_at'] = time.time() + CLI_RESTART_RESUME_DELAY
            continue
        finished = _transcript_already_finished(board, sid, entry, messages=messages)
        accessible, reason = (True, '') if finished else team_orchestrator.probe_workspace_access(entry.get('cwd'))
        with board.lock:
            if not _still_due(board, sid, entry):
                continue
            if finished:
                _discard(board, sid, entry, finished=True)
                continue
            now = time.time()
            if _expired(entry, now):
                _discard(board, sid, entry, error='重启续跑已超过时限，请重新发送。')
                continue
            if not accessible:
                if reason == 'blocked':
                    entry['resume_at'] = time.time() + CLI_RESTART_RESUME_DELAY
                else:
                    error = '重启续跑失败：工作目录已不存在。' if reason == 'missing' else '重启续跑失败：无法访问工作目录。'
                    _discard(board, sid, entry, error=error)
                continue
            attempts = _recent_attempts(entry, now) + [now]
            request_id = f'cli_restart_{uuid.uuid4().hex[:16]}'
            spec = _resume_spec(entry, request_id, attempts,
                                _user_prompt_already_landed(board, sid, entry, messages=messages))
            saved = _checkpoints(board)
            checkpoint = dict(saved[sid], recovery_attempts=attempts,
                              restart_attempts=saved[sid].get('restart_attempts', 0) + 1)
            _save(board, {**saved, sid: checkpoint})
            entry['resume_request_id'] = request_id
            board.followups[sid] = {
                'provider': entry['provider'], 'status': 'starting', 'client_request_id': request_id,
                'submitted_at': now, 'updated_at': now, 'original_prompt': spec['clean_prompt'],
            }
        try:
            # The restored request uses a new ID. Retire the old placeholder if it had not landed.
            _retire_outbox(sid, entry['request_id'])
            if spec['provider'] == 'codex' and any(spec.get(key) for key in _CODEX_CHANNEL_FIELDS):
                _launch_channel_bound_codex_restart(board, sid, spec)
            else:
                dispatch.launch_cli_followup_spec(board, sid, spec)
        except CliRestartCancelled:
            with board.lock:
                _discard(board, sid, entry)
                if (board.followups.get(sid) or {}).get('client_request_id') == request_id:
                    board.followups.pop(sid)
        except Exception as exc:
            _LOG.warning('Unable to restart interrupted CLI turn: %s', type(exc).__name__)
            with board.lock:
                _discard(board, sid, entry)
                clear_inflight_cli_turn(board, sid, request_id=request_id)
                current = (board.followups.get(sid) or {}).get('client_request_id') == request_id
            if current:
                board.update_followup(sid, status='failed', error='重启续跑启动失败，请重新发送。',
                                      _cli_request_id=request_id)
        else:
            with board.lock:
                _discard(board, sid, entry)
            dispatched += 1
    return dispatched
