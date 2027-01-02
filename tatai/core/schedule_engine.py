"""Run the persisted Tower schedules through the board's existing host transports."""

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
import inspect
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import antigravity_followups
import followup_outbox

from tatai import paths
from tatai.core import (
    dispatch, hook_protocol, schedule_cron, schedule_store, session_settlement, team_orchestrator, teams,
    transcripts, turn_triggers, watch_observer,
)
from tatai.core.followup_state import session_busy
from tatai.core.observed import persist_observed
from tatai.core.permissions import scheduled_session_launch
from tatai.hosts.antigravity.app import cancel_antigravity_invocation
from tatai.hosts.antigravity.state import antigravity_launches, antigravity_sidecar, effective_antigravity_transport
from tatai.web.handlers.worktree import (
    WorktreeLaunch, _session_launcher, bound_worktree, restore_cleaned_worktree_cwd, worktree_gc_admission,
)

_LOG = logging.getLogger(__name__)
_TAIL_BYTES = 8192
_OBSERVATION_BYTES = 65536
_SUMMARY_CHARS = 2400
_SCRIPT_TERM_GRACE = 1.0
_LIVE_FOLLOWUPS = frozenset({'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval'})
_PROBE_ERROR_MARKER = b'TOWER_PROBE_ERROR'
_PROBE_ERROR_STDERR = re.compile(
    r'Traceback \(most recent call last\):|\b(?:SyntaxError|IndentationError|NameError|ImportError|'
    r'ModuleNotFoundError|TypeError|ValueError|FileNotFoundError|PermissionError|OSError|RuntimeError):|'
    r'\bCalledProcessError\b|command not found|syntax error|Permission denied\s*\(|'
    r'Could not resolve hostname|Connection refused|Connection timed out|Connection closed by|'
    r'Host key verification failed|\b(?:Kerberos|kinit|GSSAPI)\b|Ticket expired|Authentication failed',
    re.IGNORECASE,
)


def settle_periodic_watch_turn(board, session_id, request_id, final_text, *, has_error=False,
                               needs_human=False, now=None):
    """Common host completion hook; only an explicit safe waiting tag can suppress a turn."""
    parsed = turn_triggers.parse_watch_control_tags(final_text)
    verdict = dict(is_periodic=False, quiet_noop=False, done=False, summary=parsed['summary'],
                   clean_text=parsed['clean_text'], job_id=None)
    data_dir = getattr(board, 'data_dir', None)
    trigger = turn_triggers.load_session_triggers(session_id, [request_id], data_dir=data_dir).get(request_id) or {}
    if trigger.get('kind') != 'async_watch' or trigger.get('watch_trigger') != 'periodic_check':
        return verdict
    unsafe = (has_error or needs_human or trigger.get('quiet_noop') is False
              or turn_triggers._watch_turn_unsafe([trigger])
              or bool(re.search(r'<tower-(?:worktree|merge-to-main|deploy|checkpoint|question|confirm)\b',
                                final_text or '', re.I)))
    done = parsed['done'] or trigger.get('watch_done') is True
    quiet = bool(parsed['still_waiting'] and not done and not unsafe)
    summary = parsed['summary'] or parsed['clean_text'][:240]
    verdict.update(is_periodic=True, quiet_noop=quiet, done=done, summary=summary, job_id=trigger.get('job_id'))
    turn_triggers.mark_turn_trigger_outcome(session_id, request_id, quiet_noop=quiet,
                                                     quiet_summary=summary, watch_done=done, data_dir=data_dir)
    if trigger.get('job_id'):
        schedule_store.record_periodic_watch_check(trigger['job_id'], run_id=trigger.get('run_id'),
                                                  request_id=request_id, checked_at=now, summary=summary,
                                                  outcome='done' if done else 'error' if has_error else
                                                  'needs_human' if needs_human else 'still_waiting' if quiet else 'report',
                                                  complete=done)
    if board is not None and callable(getattr(board, 'bump_event_seq', None)):
        try:
            board.bump_event_seq()
        except Exception as exc:
            _LOG.warning('Periodic watch event publication failed (%s)', type(exc).__name__)
    return verdict


def _notify_todo_sink(board, method_name, *args, **kwargs):
    try:
        fn = getattr(board, 'notify_todo_sink', None)
        if callable(fn):
            fn(method_name, *args, **kwargs)
    except Exception:
        pass


class _Stopped(Exception):
    pass


class _Canceled(Exception):
    pass


class _TurnFailed(RuntimeError):
    pass


@dataclass
class _Execution:
    job: dict
    run: dict
    cancel: threading.Event = field(default_factory=threading.Event)
    future: object = None
    active_sid: str = ''
    predecessors: tuple = ()


def _lineage(job, run):
    meta = job.get('watch_meta') or {}
    return {
        'root_run_id': job.get('root_run_id') or run['run_id'],
        'job_kind': job['job_kind'],
        'parent_job_id': meta.get('parent_job_id') or '',
        'parent_run_id': meta.get('parent_run_id') or '',
    }


def _script_environment(job, run):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', TOWER_SCHEDULE_JOB_ID=job['job_id'],
               TOWER_SCHEDULE_RUN_ID=run['run_id'], TOWER_SCHEDULE_SPAWN_DEPTH=str(job['spawn_depth'] + 1))
    env.update({f'TOWER_SCHEDULE_{key.upper()}': value for key, value in _lineage(job, run).items()})
    return env


def _marked_prompt(job, run, spawn_depth, prompt):
    lineage = ' '.join(f'{key}="{escape(value, quote=True)}"' for key, value in _lineage(job, run).items())
    return (
        f'{prompt}\n\n<tower-schedule-run job_id="{job["job_id"]}" run_id="{run["run_id"]}" '
        f'spawn_depth="{spawn_depth}" {lineage}>'
        '\n此回合由 Tower 定时任务触发。\n</tower-schedule-run>'
    )


def _summary(value):
    return value.strip()[:_SUMMARY_CHARS] if isinstance(value, str) else ''


def _message_time(value, default):
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value).timestamp()
        except (ValueError, OSError, OverflowError):
            pass
    return default


def _signal_process_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        # macOS can report EPERM for a group containing only zombies.
        if proc.poll() is None:
            try:
                os.kill(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass


def _stop_process_group(proc):
    _signal_process_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=_SCRIPT_TERM_GRACE)
    except subprocess.TimeoutExpired:
        pass
    # The leader may already have exited while a child remains in the group.
    _signal_process_group(proc, signal.SIGKILL)
    proc.wait()


def _read_tail(output):
    output.seek(max(0, output.seek(0, os.SEEK_END) - _TAIL_BYTES))
    tail = output.read().decode('utf-8', errors='replace').encode('utf-8')
    return tail[-_TAIL_BYTES:].decode('utf-8', errors='ignore')


def _matches_condition(config, exit_code, out, err):
    condition = config.get('condition', 'exit_nonzero')
    if condition == 'exit_nonzero':
        return exit_code != 0
    if condition == 'exit_zero':
        return exit_code == 0
    pattern = re.compile(config['pattern'])
    if condition == 'output_regex':
        out.seek(0)
        err.seek(0)
        return pattern.search((out.read() + b'\n' + err.read()).decode('utf-8', errors='replace')) is not None
    output = out if condition == 'stdout_regex' else err
    output.seek(0)
    return pattern.search(output.read().decode('utf-8', errors='replace')) is not None


def _has_probe_error_marker(output):
    output.seek(0)
    overlap = b''
    while chunk := output.read(_TAIL_BYTES):
        chunk = overlap + chunk
        if _PROBE_ERROR_MARKER in chunk:
            return True
        overlap = chunk[-(len(_PROBE_ERROR_MARKER) - 1):]
    return False


def _classify_script_outcome(job_kind, config, exit_code, out, err, *, status=None, error=None):
    stdout_tail, stderr_tail = _read_tail(out), _read_tail(err)
    observation = None
    if status is None:
        condition = config.get('condition', 'exit_nonzero')
        observe = job_kind == 'async_watch' and condition == watch_observer.OBSERVE_CONDITION
        matched = not observe and _matches_condition(config, exit_code, out, err)
        status = 'triggered' if matched else 'succeeded'
        if job_kind == 'async_watch':
            marker = _has_probe_error_marker(out) or _has_probe_error_marker(err)
            diagnostic = bool(_PROBE_ERROR_STDERR.search(stderr_tail))
            if observe:
                failed = exit_code != 0 or marker or diagnostic
            elif condition == 'exit_zero':
                failed = exit_code != 0 and (exit_code != 1 or diagnostic or marker)
            elif condition in {'stdout_regex', 'output_regex'}:
                failed = not matched and (exit_code < 0 or exit_code in {2, 126, 127, 255} or diagnostic or marker)
            else:
                failed = exit_code < 0 or marker
            if failed:
                status = 'failed'
                detail = (stderr_tail.strip() or stdout_tail.strip())[-600:]
                error = f'异步守望探针故障（退出码 {exit_code}）'
                if detail:
                    error += f'：{detail}'
            elif observe:
                stdout_text = stdout_tail
                if out.seek(0, os.SEEK_END) <= _OBSERVATION_BYTES:
                    out.seek(0)
                    stdout_text = out.read(_OBSERVATION_BYTES).decode('utf-8', errors='replace')
                obs = watch_observer.extract_observation(stdout_text, stderr_tail)
                if obs['ok']:
                    status, observation = 'observed', obs
                else:
                    status, error = 'failed', obs['error']
    result = {'status': status, 'triggered_condition': status == 'triggered', 'exit_code': exit_code,
              'stdout_tail': stdout_tail, 'stderr_tail': stderr_tail, 'error': error}
    if observation is not None:
        result['observation'] = observation
    return result


def _script_error(error):
    return {'status': 'failed', 'triggered_condition': False, 'exit_code': None,
            'stdout_tail': '', 'stderr_tail': '', 'error': error}


def _execute_script(job_kind, config, source, *, cwd, env, timeout, cancel, check=None, expired=None):
    command = ['/bin/sh', '-s'] if config['script_type'] in ('sh', 'shell') else [sys.executable, '-B', '-']
    with tempfile.TemporaryFile() as script, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        script.write(source.encode('utf-8'))
        script.seek(0)
        if check is not None:
            check()
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=script, stdout=out, stderr=err,
                                start_new_session=True)
        deadline = time.monotonic() + timeout
        status, error = None, None
        try:
            while proc.poll() is None:
                if cancel.is_set():
                    status, error = 'canceled', '已取消托管脚本'
                    break
                if check is not None:
                    check()
                if expired is not None and expired():
                    status = 'skipped'
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    status, error = 'failed', f'托管脚本执行超时（{timeout} 秒），已终止进程组'
                    break
                cancel.wait(min(0.1, remaining))
        except BaseException:
            if proc.poll() is None:
                _stop_process_group(proc)
            raise
        if status is not None:
            _stop_process_group(proc)
        return _classify_script_outcome(job_kind, config, proc.returncode, out, err, status=status, error=error)


def _watch_session_cwd(board, sid):
    # Read only the cwd from a snapshot reference. The original session may already have disappeared.
    task = (getattr(board, 'sessions', None) or {}).get(sid) or {}
    cwd = task.get('cwd')
    return cwd if isinstance(cwd, str) else ''


def preflight_script_check(fields, script_content, *, timeout_cap=20, observation_judge=None, cwd_hint=''):
    """Try the validated script once without creating a job or a run."""
    config = fields['target_config']
    env = _script_environment(dict(fields, job_id='preflight'), {'run_id': 'preflight'})
    try:
        with tempfile.TemporaryDirectory(prefix='tower-probe-') as scratch:
            result = _execute_script(
                fields['job_kind'], config, script_content, cwd=config.get('cwd') or scratch, env=env,
                timeout=min(config['timeout_seconds'], timeout_cap), cancel=threading.Event(),
            )
    except OSError as exc:
        return _script_error(str(exc)[:_SUMMARY_CHARS] or '探针预检无法执行')
    if result['status'] != 'observed':
        return result

    observation = result.pop('observation')
    # Recheck the candidate script independently of any cache from its previous version.
    meta = {key: value for key, value in (fields.get('watch_meta') or {}).items()
            if key not in watch_observer.OBSERVE_META_DEFAULTS}
    transition = watch_observer.evaluate_observation_transition(
        dict(fields, watch_meta=meta), observation, is_preflight=True,
        judge_fn=observation_judge or watch_observer.judge_observation, cwd=config.get('cwd') or cwd_hint,
    )
    action = transition['action']
    result.update(observe_state=observation['state_key'], observe_verdict=transition['verdict'],
                  observe_reason=transition['reason'])
    if action == 'wake':
        result.update(status='triggered', triggered_condition=True)
    elif action == 'probe_error':
        result.update(status='failed', error=transition['error'])
    else:
        result.update(status='succeeded', observe_meta=transition['meta_updates'],
                      observe_excerpt=observation['excerpt'], observe_unverified=action == 'wait_unverified')
    return result


def preflight_session_watch(board, fields, *, now=None):
    """Evaluate a native session_watch target once before registration."""
    config = fields['target_config']
    snapshot = session_settlement.evaluate_session_settlement(
        board,
        config['watch_session_id'],
        delivery_job_id=config.get('delivery_job_id'),
        wait_for_deploy=config.get('wait_for_deploy', True),
        wait_for_watches=config.get('wait_for_watches', True),
        settle_seconds=config.get('settle_seconds', 10),
        now=now,
    )
    excerpt = session_settlement.format_settlement_excerpt(snapshot)
    if snapshot['state'] == 'missing':
        return {
            'status': 'failed', 'triggered_condition': False, 'exit_code': None,
            'stdout_tail': excerpt, 'stderr_tail': '',
            'error': snapshot['reason'], 'settlement': snapshot,
        }
    if snapshot['settled']:
        return {
            'status': 'triggered', 'triggered_condition': True, 'exit_code': 0,
            'stdout_tail': excerpt, 'stderr_tail': '',
            'error': None, 'settlement': snapshot,
        }
    return {
        'status': 'succeeded', 'triggered_condition': False, 'exit_code': 1,
        'stdout_tail': excerpt, 'stderr_tail': '',
        'error': None, 'settlement': snapshot,
    }


class ScheduleEngine:
    """Own the poller, bounded script and session pools, and lifecycle of schedule runs.

    An injected session_launcher is a factory taking the board and returning a
    WorktreeLaunch handler. An injected followup_dispatcher takes (board, sid, spec).
    """

    def __init__(self, board, *, tick_seconds=2.0, wake_grace_seconds=10.0, wake_jump_threshold=30.0,
                 max_workers=4, turn_timeout_seconds=3600.0, clock=time.time, monotonic=time.monotonic,
                 session_launcher=None, followup_dispatcher=None, observation_judge=None):
        self.board = board
        self.tick_seconds = tick_seconds
        self.wake_grace_seconds = wake_grace_seconds
        self.wake_jump_threshold = wake_jump_threshold
        self.turn_timeout_seconds = turn_timeout_seconds
        self.clock = clock
        self.monotonic = monotonic
        self.session_launcher = session_launcher or _session_launcher
        self.followup_dispatcher = followup_dispatcher
        self.observation_judge = observation_judge or watch_observer.judge_observation
        self._max_workers = max_workers
        self._lock = threading.RLock()
        self._tick_lock = threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._script_pool = self._session_pool = None
        self._thread = None
        self._executions = {}
        self._last_clock = (self.clock(), self.monotonic())
        self._resume_at = None
        self._idle_sessions = set()

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            if self._stopping.is_set() and self._executions:
                raise RuntimeError('上一轮调度器仍在退出')
            self._stopping.clear()
            self._last_clock = self.clock(), self.monotonic()
            self._resume_at = None
            self._thread = threading.Thread(target=self._loop, name='tower-scheduler', daemon=True)
            self._thread.start()

    def stop(self, timeout=5.0):
        deadline = time.monotonic() + max(0, timeout)
        with self._lock:
            self._stopping.set()
            self._wake.set()
            thread, pools = self._thread, (self._script_pool, self._session_pool)
            futures = [entry.future for entry in self._executions.values() if entry.future is not None]
            self._script_pool = self._session_pool = None
        for pool in pools:
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0, deadline - time.monotonic()))
        unfinished = [future for future in futures if not future.done()]
        if unfinished:
            wait(unfinished, timeout=max(0, deadline - time.monotonic()))

    def notify_changed(self):
        self._wake.set()

    def _loop(self):
        try:
            with self._tick_lock:
                self._recover_callback_outbox()
                for run in schedule_store.list_running_runs():
                    job = schedule_store.get_job(run['job_id'])
                    if job and job['status'] != 'callback_pending':
                        self._submit(job, run, recover=True)
        except Exception as exc:
            _LOG.error('Schedule recovery failed (%s)', type(exc).__name__)
        while not self._stopping.is_set():
            self._wake.clear()
            try:
                self.tick_once()
            except Exception as exc:
                _LOG.error('Schedule tick failed (%s)', type(exc).__name__)
            self._wake.wait(self.tick_seconds)

    def tick_once(self, now=None, *, bypass_wake_delay=False):
        """Claim due jobs, enqueue execution and return the claimed run records."""
        with self._tick_lock:
            if self._stopping.is_set():
                return []
            wall = self.clock() if now is None else now
            mono = self.monotonic()
            prev_wall, prev_mono = self._last_clock
            self._last_clock = wall, mono
            if (wall - prev_wall) - (mono - prev_mono) >= self.wake_jump_threshold:
                self._resume_at = mono + self.wake_grace_seconds
            if self._resume_at is not None:
                if mono >= self._resume_at:
                    self._resume_at = None
                elif not bypass_wake_delay:
                    return []
            with self._lock:
                idle_sessions = tuple(self._idle_sessions)
                self._idle_sessions.clear()
            for sid in idle_sessions:
                for event in schedule_store.claim_due_callback_events(wall, session_id=sid):
                    self._submit_callback_event(event)
            for event in schedule_store.claim_due_callback_events(wall):
                self._submit_callback_event(event)
            claimed, recorded = schedule_store.claim_due_jobs(wall)
            for job, run in claimed:
                self._submit(job, run)
            for job, run in recorded:
                self._submit(job, run, terminal=True)
            if claimed or recorded:
                self._bump()
            return [run for _, run in claimed]

    def trigger_now(self, job_id):
        with self._tick_lock:
            if self._stopping.is_set():
                raise schedule_store.ScheduleValidationError('调度器正在关闭', status=503)
            job = schedule_store.get_job(job_id)
            if job is None:
                raise schedule_store.ScheduleValidationError('定时任务不存在', status=404)
            run = schedule_store.create_manual_run(job_id, now=self.clock())
            self._submit(job, run)
            self._bump()
            return run

    def cancel_run(self, run_id):
        with self._tick_lock:
            run = schedule_store.get_run(run_id)
            if run is None:
                raise schedule_store.ScheduleValidationError('运行记录不存在', status=404)
            if run['status'] != 'running':
                return run
            with self._lock:
                execution = self._executions.get(run_id)
                if execution is not None:
                    execution.cancel.set()
                    if not execution.future.cancel():
                        return schedule_store.get_run(run_id) or run
            job = schedule_store.get_job(run['job_id'])
            if job is None:
                raise schedule_store.ScheduleValidationError('定时任务不存在', status=404)
        if execution is None and run.get('target_session_id') and job['job_kind'] != 'async_watch':
            self._interrupt(run['target_session_id'], run.get('request_id'))
        return self._finish(job, run, 'canceled', error='已取消定时运行')

    def cancel_pending_job_runs(self, job_id):
        self._cancel_pending_watches(lambda job: job['job_id'] == job_id)

    def cancel_pending_session_watch_runs(self, session_id):
        self._cancel_pending_watches(lambda job: job['created_by_session_id'] == session_id)

    def _cancel_pending_watches(self, matches):
        canceled = []
        with self._lock:
            # Canceling a queued future can call _discard synchronously.
            for entry in tuple(self._executions.values()):
                if (entry.job['job_kind'] == 'async_watch' and matches(entry.job) and entry.run['status'] == 'running'
                        and not entry.active_sid and not entry.run.get('request_id')):
                    entry.cancel.set()
                    if entry.future.cancel():
                        canceled.append(entry)
        for entry in canceled:
            self._finish_canceled(entry)

    def is_session_scheduled_active(self, session_id):
        if not session_id or self._stopping.is_set():
            return False
        with self._lock:
            owned_requests = {
                entry.run.get('request_id')
                for entry in self._executions.values()
                if entry.active_sid == session_id and not entry.cancel.is_set()
            }
        with self.board.lock:
            state = self.board.followups.get(session_id) or {}
            return bool(state.get('client_request_id') and state['client_request_id'] in owned_requests
                        and state.get('status') in _LIVE_FOLLOWUPS)

    def _submit(self, job, run, *, recover=False, terminal=False):
        with self._lock:
            run_id = run['run_id']
            if self._stopping.is_set() or run_id in self._executions:
                return
            predecessors = []
            if not recover and not terminal and job['target_kind'] == 'script_check' and job['overlap_policy'] == 'cancel_prev':
                for prior in self._executions.values():
                    if prior.job['job_id'] == job['job_id'] and prior.run['status'] == 'running':
                        prior.cancel.set()
                        predecessors.append(prior.future)
            entry = _Execution(job, run, predecessors=tuple(predecessors))
            self._executions[run_id] = entry
            watch = job['job_kind'] == 'async_watch'
            script = (job['target_kind'] in ('script_check', 'session_watch') and not terminal
                      and (not recover or (watch and not run.get('watch_trigger')))
                      and (not watch or self._watch_now(entry) < job['expires_at']))
            self._enqueue(entry, self._execute, recover, terminal, script=script)

    def _enqueue(self, entry, work, *args, script=False):
        name = '_script_pool' if script else '_session_pool'
        pool = getattr(self, name)
        if pool is None:
            pool = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix=name[1:])
            setattr(self, name, pool)
        entry.future = pool.submit(work, entry, *args)
        entry.future.add_done_callback(lambda future: self._discard(entry, future))

    def _discard(self, entry, future):
        with self._lock:
            if entry.future is future:
                self._executions.pop(entry.run['run_id'], None)

    def _check(self, entry):
        if self._stopping.is_set():
            raise _Stopped
        if entry.cancel.is_set():
            raise _Canceled

    def _pause(self, entry, seconds=None):
        self._check(entry)
        entry.cancel.wait(min(self.tick_seconds, 0.25) if seconds is None else seconds)
        self._check(entry)

    def _watch_now(self, entry):
        return max(self.clock(), entry.run['started_at'])

    def _execute(self, entry, recover, terminal):
        self._run_execution(entry, self._execute_phase, recover, terminal)

    def _run_execution(self, entry, action, *args):
        job, run = entry.job, entry.run
        try:
            self._check(entry)
            action(entry, *args)
        except _Stopped:
            # Host state remains eligible for recovery by the next engine instance.
            pass
        except _Canceled:
            self._finish_canceled(entry)
        except schedule_store.ScheduleValidationError as exc:
            if exc.status != 404 or schedule_store.get_run(run['run_id']) is not None:
                self._finish(job, run, 'failed', error=str(exc)[:_SUMMARY_CHARS])
        except Exception as exc:
            _LOG.warning('Schedule run %s failed (%s)', run['run_id'], type(exc).__name__)
            eid = getattr(entry, 'callback_event_id', None)
            event = schedule_store.get_callback_event(eid) if eid else None
            if event and event['status'] == 'delivering':
                self._retry_callback(entry, event, str(exc)[:_SUMMARY_CHARS] or '回调暂不可用')
            else:
                self._finish(job, run, 'failed', error=str(exc)[:_SUMMARY_CHARS] or '定时任务执行失败')

    def _finish_canceled(self, entry):
        job, run = entry.job, entry.run
        if entry.active_sid and job['job_kind'] != 'async_watch':
            self._interrupt(entry.active_sid, run.get('request_id'))
        if job['job_kind'] == 'async_watch' and not entry.active_sid and not run.get('request_id'):
            current = schedule_store.get_run(run['run_id'])
            if current and current['status'] == 'running':
                self._finish(job, run, 'canceled', error='已取消定时运行', notify_status='suppressed_canceled')
            self._bump()
            return
        self._finish(job, run, 'canceled', error='已取消定时运行')

    def _execute_phase(self, entry, recover, terminal):
        job, run = entry.job, entry.run
        if terminal:
            self._notify(job, run)
            return
        current = schedule_store.get_run(run['run_id'])
        if not current or current['status'] != 'running':
            return
        if job['job_kind'] == 'async_watch':
            if run.get('watch_trigger') and not run.get('request_id'):
                self._watch_callback(entry)
                return
            if not run.get('watch_trigger'):
                current_job = schedule_store.get_job(job['job_id'])
                if not current_job or current_job['status'] != 'active':
                    if (current_job and current_job['status'] == 'paused_error' and current.get('error')
                            and current_job['watch_meta'].get('paused_by') == 'probe_error'):
                        # Budget exhaustion can pause the probe immediately before the run is settled.
                        self._finish(current_job, current, 'failed', error=current['error'])
                    else:
                        self._finish(job, run, 'skipped', summary='异步守望已暂停或注销')
                    return
                entry.job = job = current_job
                chain = schedule_store.watch_chain_state(job['root_run_id'])
                if schedule_store.is_periodic_watch(job):
                    expired = (self._watch_now(entry) >= job['expires_at']
                               or self._watch_now(entry) >= chain['expires_at']
                               or chain['remaining_wakeups'] <= 1)
                    self._wake_watch(entry, 'expired' if expired else 'periodic_check')
                elif self._watch_now(entry) >= job['expires_at'] or (chain['remaining_wakeups'] <= 0 and job['target_kind'] != 'script_check'):
                    self._wake_watch(entry, 'expired')
                elif job['target_kind'] == 'script_check':
                    self._script(entry)
                elif job['target_kind'] == 'session_watch':
                    self._session_watch(entry)
                else:
                    self._wake_watch(entry, 'relay')
                return
        if job['job_kind'] == 'async_watch':
            return  # acked watches do not await or interrupt business execution
        if recover:
            self._recover(entry)
        elif job['target_kind'] == 'script_check':
            self._script(entry)
        else:
            result = self._session(entry, job['target_kind'], job['target_config'], job['spawn_depth'])
            self._finish(job, run, result.pop('status'), **result)

    def _finish(self, job, run, status, **fields):
        handed_off = fields.pop('handed_off', False)
        canceled = status == 'canceled'
        delivered_reply = status == 'succeeded' and run.get('request_id') and fields.get('summary')
        if run.get('watch_trigger') == 'probe_error' and fields.get('notify_status') != 'suppressed_canceled':
            status = 'failed'
            fields['error'] = run['error']
        elif handed_off:
            status = 'succeeded'
            fields['notify_status'] = 'suppressed_handoff'
        try:
            settled = schedule_store.finish_run(run['run_id'], status=status, now=self.clock(), **fields)
        except schedule_store.ScheduleValidationError as exc:
            if exc.status == 404:
                return run
            raise
        if settled.get('notify_status') in ('suppressed_handoff', 'suppressed_acked'):
            self._bump()
        if (job['job_kind'] == 'async_watch' and not (delivered_reply or handed_off or canceled)
                and settled['status'] in {'failed', 'skipped'} and settled.get('notify_status') is None):
            self._mark_watch_pause_unread(job, settled)
        return self._notify(job, settled, auto_paused=settled['auto_paused'])

    def _mark_watch_pause_unread(self, job, run):
        current = schedule_store.get_job(job['job_id'])
        # A pause/cancel or retry can supersede the failed run before it is published.
        if not current or (current['status'] != 'paused_error' and not schedule_store.is_watch_parked(current)):
            return
        sid = current['created_by_session_id']
        if not sid:
            return
        when = run['finished_at']
        lock = getattr(self.board, 'lock', None)
        sessions = getattr(self.board, 'sessions', None)
        if lock is None or not isinstance(sessions, dict):
            return
        with lock:
            task = sessions.get(sid)
            if not task or task.get('status') == 'running':
                return
            task.update(
                app_unread=True,
                last_activity_at=max(task.get('last_activity_at') or 0, when),
                updated_at=max(task.get('updated_at') or 0, when),
            )
        persist_observed(self.board)
        self._bump()

    def _notify(self, job, run, *, auto_paused=False):
        if run.get('notify_status') is not None:
            return run
        status = 'disabled'
        try:
            factory = getattr(self.board, 'feishu_service', None)
            service = factory() if callable(factory) else None
            send = getattr(service, 'send_schedule_notice', None)
            if callable(send):
                quiet = job.get('quiet_hours')
                silent = bool(quiet and quiet['action'] == 'silent' and any(
                    schedule_cron.is_in_quiet_hours(ts, quiet, job.get('timezone'))
                    for ts in (run['started_at'], self.clock())
                ))
                target = None
                if run.get('target_session_id'):
                    from tatai.integrations.feishu.service import session_url
                    target = session_url(self.board, run['target_session_id'])
                current_job = schedule_store.get_job(job['job_id']) or job
                status = send(current_job, run, auto_paused=auto_paused, quiet_silent=silent, target_url=target)
        except Exception as exc:
            _LOG.warning('Schedule notification failed (%s)', type(exc).__name__)
            status = 'failed'
        try:
            updated = schedule_store.update_run(run['run_id'], notify_status=status)
        except schedule_store.ScheduleValidationError as exc:
            if exc.status != 404:
                raise
            updated = run
        finally:
            self._bump()
        return dict(updated, auto_paused=auto_paused)

    def _bump(self):
        try:
            self.board.bump_event_seq()
        except Exception as exc:
            _LOG.warning('Schedule event publication failed (%s)', type(exc).__name__)

    def _metadata(self, entry, **fields):
        entry.run.update(schedule_store.update_run(entry.run['run_id'], **fields))

    def _session(self, entry, target_kind, config, depth, *, system_trigger=None, display_prompt=None):
        deadline = self.monotonic() + self.turn_timeout_seconds
        prompt = _marked_prompt(entry.job, entry.run, depth, config['prompt'])
        is_new_session = target_kind == 'new_session'
        if system_trigger is None:
            system_trigger = turn_triggers.build_schedule_trigger(
                entry.job, entry.run, prompt=config['prompt'], is_new_session=is_new_session,
            )
        clean_display = config['prompt'] if display_prompt is None else display_prompt
        if is_new_session:
            self._launch_session(entry, config, prompt, deadline, system_trigger, clean_display)
        else:
            skipped = self._followup(entry, config, prompt, deadline, system_trigger, clean_display)
            if skipped:
                return skipped
        return self._await_turn(entry, deadline)

    def _check_deadline(self, entry, deadline):
        self._check(entry)
        if self.monotonic() >= deadline:
            if entry.active_sid:
                self._interrupt(entry.active_sid, entry.run.get('request_id'))
            raise _TurnFailed('定时会话等待回合终态超时')

    def _restore_worktree(self, sid, task):
        record = bound_worktree(self.board, sid, native_id=task.get('native_session_id'), include_inactive=True)
        if (record and record['managed_by_tower'] and record['status'] == 'cleaned'
                and not Path(record['worktree_path']).exists()
                and not restore_cleaned_worktree_cwd(self.board, sid, record=record)):
            raise _TurnFailed('目标会话的托管 Worktree 已回收，恢复工作目录失败')

    def _worktree_delivery_busy(self, sid, *, candidate_watch_job=None):
        from tatai.web.handlers import worktree as worktree_handlers
        fn = getattr(worktree_handlers, 'worktree_delivery_busy', None)
        if callable(fn):
            return fn(self.board, sid, candidate_watch_job=candidate_watch_job)
        return None

    def _followup(self, entry, config, prompt, deadline, system_trigger, clean_display):
        board = self.board
        root = config['session_id']
        request_id = 'schedule_' + entry.run['run_id']
        while True:
            self._check_deadline(entry, deadline)
            team = teams.is_team_session(root)
            if not team:
                owner_root = teams.root_for_worker_session(root)
                if owner_root and teams.is_team_session(owner_root):
                    root = owner_root
                    team = True
            sid = root if team else teams.resolve_single_model_target(root) or root
            with board.lock:
                task = dict(board.sessions.get(sid) or {})
                if not task:
                    raise _TurnFailed('目标会话未被看板收录')
                provider = task.get('provider') or 'codex'
                if provider == 'trae':
                    raise _TurnFailed('TRAE 会话不支持定时追问')
                busy = session_busy(board, sid)
            if entry.run.get('target_session_id') != sid:
                self._metadata(entry, target_session_id=sid)
            candidate_watch_job = entry.job if entry.job['job_kind'] == 'async_watch' else None
            delivery_busy = bool(self._worktree_delivery_busy(sid, candidate_watch_job=candidate_watch_job))
            if not busy and not delivery_busy:
                with worktree_gc_admission(board, sid):
                    delivery_busy = bool(self._worktree_delivery_busy(sid, candidate_watch_job=candidate_watch_job))
                    if not delivery_busy:
                        if entry.job['job_kind'] == 'async_watch' and not self._watch_wakeup_still_live(entry):
                            return {'status': 'skipped', 'summary': '异步守望已暂停或注销，已作废排队唤醒',
                                    'notify_status': 'suppressed_canceled', 'target_session_id': sid}
                        self._restore_worktree(sid, task)
                        self._check_deadline(entry, deadline)
                        if team:
                            if self._start_team(entry, sid, prompt, request_id, system_trigger, clean_display):
                                return None
                        elif self._start_host(entry, sid, provider, config, prompt, request_id, system_trigger, clean_display):
                            return None
            if entry.job['overlap_policy'] != 'queue' and entry.job['job_kind'] != 'async_watch':
                return {'status': 'skipped', 'summary': ('目标会话正在执行或等待 Worktree 合回部署，按重叠策略跳过'
                                                         if delivery_busy else '目标会话正忙，按重叠策略跳过'),
                        'target_session_id': sid}
            self._pause(entry)

    def _watch_wakeup_still_live(self, entry):
        run = schedule_store.get_run(entry.run['run_id'])
        if not run or run['status'] != 'running':
            return False
        job = schedule_store.get_job(entry.job['job_id'])
        return bool(job and (job['status'] != 'paused' or schedule_store.is_watch_parked(job)))

    def _reserve_followup(self, entry, sid, request_id):
        with self._lock:
            self._check(entry)
            if getattr(entry, 'callback_event_id', None):
                event = schedule_store.get_callback_event(entry.callback_event_id)
                if not event or event['status'] != 'delivering':
                    raise _Canceled
                self._metadata(entry, target_session_id=sid, request_id=request_id)
            elif entry.job['job_kind'] == 'async_watch':
                run = schedule_store.claim_watch_wakeup(entry.run['run_id'],
                                                         target_session_id=sid, request_id=request_id)
                if run is None:
                    raise _Canceled
                entry.run.update(run)
            else:
                self._metadata(entry, target_session_id=sid, request_id=request_id)

    def _release_followup(self, entry):
        with self._lock:
            entry.active_sid = ''
            entry.run['request_id'] = None
            self._metadata(entry, request_id=None)

    def _start_team(self, entry, sid, prompt, request_id, system_trigger, clean_display):
        self._reserve_followup(entry, sid, request_id)
        entry.active_sid = sid
        try:
            data_dir = getattr(self.board, 'data_dir', None)
            turn_triggers.record_turn_trigger(sid, request_id, system_trigger, data_dir=data_dir)
            hook_protocol.register_dispatch_intent(
                self.board, session_id=sid, request_id=request_id, raw_text=clean_display,
                delivered_prompt=prompt, input_kind='scheduled', source='schedule',
            )
            self._check(entry)
            accepted = team_orchestrator.start_team_turn(
                self.board, sid, prompt=prompt, display_text=clean_display, request_id=request_id,
                require_idle=True, system_trigger=system_trigger,
            )
        except team_orchestrator.TeamBusyError:
            self._release_followup(entry)
            return False
        except (_Canceled, _Stopped):
            self._release_followup(entry)
            raise
        if accepted and accepted != request_id:
            turn_triggers.record_turn_trigger(sid, accepted, system_trigger, data_dir=data_dir)
            self._metadata(entry, request_id=accepted)
        return True

    def _start_host(self, entry, sid, provider, config, prompt, request_id, system_trigger=None, clean_display=None):
        board = self.board
        if clean_display is None:
            clean_display = config['prompt']
        if system_trigger is None:
            system_trigger = turn_triggers.build_schedule_trigger(
                getattr(entry, 'job', {}), getattr(entry, 'run', {}), prompt=clean_display,
            )
        reservation = {
            'provider': provider, 'client_request_id': request_id, 'status': 'starting',
            'submitted_at': self.clock(), 'original_prompt': clean_display, '_schedule_admission': True,
            'system_trigger_kind': system_trigger.get('kind'), 'input_kind': 'scheduled', 'intent_source': 'schedule',
            'suppress_outbox': True,
        }
        with board.lock:
            if sid not in board.sessions or session_busy(board, sid):
                return False
            task = dict(board.sessions[sid])
            hint = (getattr(board, 'antigravity_transcripts', None) or {}).get(sid)
            previous = board.followups.get(sid)
            board.followups[sid] = reservation
        sidecar = provider == 'antigravity' and effective_antigravity_transport(task, transcript_hint=hint) == 'app'
        delivered_prompt = (
            antigravity_followups.delivery_text(prompt, request_id) if sidecar else
            dispatch.cli_dispatch_prompt(board, provider, sid, prompt, request_id, force_request_tag=True)
        )
        spec = {
            'provider': provider, 'request_id': request_id, 'clean_prompt': clean_display,
            'raw_prompt': prompt, 'prompt': delivered_prompt, 'system_trigger': system_trigger,
            'system_trigger_kind': system_trigger.get('kind'),
            'model': config.get('model'), 'effort': config.get('effort'),
            'input_kind': 'scheduled', 'intent_source': 'schedule',
        }
        if sidecar:
            spec.update(transport='app_sidecar', model=None, effort=None)
        try:
            self._reserve_followup(entry, sid, request_id)
            try:
                turn_triggers.record_turn_trigger(
                    sid, request_id, system_trigger, data_dir=getattr(board, 'data_dir', None),
                )
                self._check(entry)
            except (_Canceled, _Stopped):
                self._release_followup(entry)
                raise
            entry.active_sid = sid
            if self.followup_dispatcher is not None:
                dispatch.register_followup_intent(board, sid, spec, spec['prompt'])
                self.followup_dispatcher(board, sid, spec)
            else:
                # The schedule run owns cancellation and recovery. A browser outbox
                # receipt would independently render a pending human message.
                board.record_followup_request(sid, request_id)
                if getattr(entry, 'callback_event_id', None) and not sidecar:
                    # We already hold GC admission and checked/explicitly restored cleaned resources.
                    # The generic wrapper unconditionally restores worktrees and must not run for watches.
                    with dispatch._preserve_outbox_suppression(board, sid, spec):
                        dispatch._launch_cli_followup_spec(board, sid, spec)
                else:
                    launch = dispatch.dispatch_antigravity_sidecar_followup if sidecar else dispatch.launch_cli_followup_spec
                    launch(board, sid, spec)
        except Exception:
            with board.lock:
                if board.followups.get(sid) is reservation and reservation.get('_schedule_admission'):
                    if previous is None:
                        board.followups.pop(sid, None)
                    else:
                        board.followups[sid] = previous
            raise
        finally:
            dispatch.suppress_followup_outbox(board, sid, request_id)
        return True

    def _launch_session(self, entry, config, prompt, deadline, system_trigger, clean_display):
        from tatai.core import dispatch_provenance
        team_id = config.get('team_id')
        mode = config.get('worktree_mode') or 'direct'
        if mode not in ('direct', 'worktree', 'readonly_main'):
            raise _TurnFailed('定时新建会话需要可直接启动的 Worktree 模式')
        payload = {
            'host': 'team' if team_id or config.get('team') else config['host'],
            'folderPath': config['cwd'], 'prompt': prompt,
            'worktree_mode': mode,
        }
        for key in ('model', 'effort', 'team', 'referenced_sessions', 'worktree_base_ref', 'worktree_auto_merge',
                    'worktree_auto_deploy'):
            if key in config:
                payload[key] = config[key]
        if team_id:
            selected = next((preset for preset in teams.load_catalog()['presets'] if preset['id'] == team_id), None)
            if selected is None:
                raise _TurnFailed('指定的协同编队模板不存在')
            payload.update(team_id=team_id, presetId=team_id, team=selected)
        launch = WorktreeLaunch(self.board, payload)
        launch_id = launch.reservation_id
        if getattr(entry, 'callback_event_id', None):
            schedule_store.update_callback_payload(entry.callback_event_id, {
                'new_session_launch_id': launch_id, 'new_session_launch_started_at': self.clock(),
            })
        request_id = 'launch_' + launch_id
        data_dir = getattr(self.board, 'data_dir', None)
        turn_triggers.record_turn_trigger('', request_id, system_trigger, data_dir=data_dir)
        self._metadata(entry, request_id=request_id)
        # The session is not bound yet. Carry the correlation ID through the
        # launcher's worktree, language and host-specific wrappers.
        delivered_prompt = f'<session-board-request>{request_id}</session-board-request>\n{prompt}'
        launch.payload = {**payload, 'prompt': delivered_prompt, 'client_request_id': request_id,
                          '_resolved_dispatch_source': dispatch_provenance.build_schedule_dispatch_source(self.board, entry.job),
                          '_dispatch_resolved': True}
        hook_protocol.register_dispatch_intent(
            self.board, request_id=request_id, raw_text=clean_display, delivered_prompt=delivered_prompt,
            input_kind='scheduled', source='schedule',
        )
        if payload['host'] == 'antigravity':
            sidecar_request_id = 'launch_' + launch_id.replace('-', '')
            if sidecar_request_id != request_id:
                turn_triggers.record_turn_trigger('', sidecar_request_id, system_trigger, data_dir=data_dir)
            hook_protocol.register_dispatch_intent(
                self.board, request_id=sidecar_request_id, provider='antigravity', raw_text=clean_display,
                delivered_prompt=antigravity_followups.delivery_text(delivered_prompt, sidecar_request_id),
                input_kind='scheduled', source='schedule',
            )
        with scheduled_session_launch():
            handler = self.session_launcher(self.board)
            if not callable(getattr(handler, 'current_principal', None)):
                handler.current_principal = lambda: SimpleNamespace(kind='local_tool', authenticated=True)
            code, body = launch.run(handler)
        if not isinstance(body, dict):
            raise _TurnFailed('定时任务新建会话返回无效')
        if code >= 400 or body.get('ok') is False:
            raise _TurnFailed(str(body.get('error') or '定时任务新建会话失败'))
        sid = body.get('threadId') or body.get('session_id')
        if not sid and (body.get('pending') or body.get('launchId')):
            if getattr(entry, 'callback_event_id', None):
                schedule_store.update_callback_payload(entry.callback_event_id, {
                    'new_session_launch_id': body.get('launchId') or launch_id})
                return False
            sid = self._wait_launch(entry, body.get('launchId') or launch_id, deadline)
        if not sid:
            raise _TurnFailed('新建会话未返回会话 ID')
        self._attach_new_turn(entry, sid)

    def _find_launch(self, launch_id):
        with self.board.lock:
            pending = dict(antigravity_launches(self.board).get(launch_id) or {})
            for sid, task in self.board.sessions.items():
                if task.get('launch_id') == launch_id or (sid == launch_id and task.get('is_team_root')):
                    return sid, pending
        return pending.get('session_id'), pending

    def _wait_launch(self, entry, launch_id, deadline):
        while True:
            sid, pending = self._find_launch(launch_id)
            if sid:
                return sid
            runner = pending.get('runner')
            error = pending.get('error') or getattr(runner, 'stream_error', None)
            if error:
                raise _TurnFailed(str(error))
            try:
                self._check_deadline(entry, deadline)
                self._pause(entry)
            except (_Canceled, _TurnFailed):
                if callable(getattr(runner, 'interrupt', None)):
                    runner.interrupt()
                raise

    def _attach_new_turn(self, entry, sid):
        from tatai.core import dispatch_provenance
        if entry.job.get('target_kind') == 'new_session':
            try:
                if sid not in dispatch_provenance.load_session_dispatch_sources(self.board):
                    dispatch_provenance.set_session_dispatch_source(self.board, sid,
                        dispatch_provenance.build_schedule_dispatch_source(self.board, entry.job))
            except (OSError, ValueError):
                pass
        launch_request_id = entry.run['request_id']
        request_id = launch_request_id
        launch_ids = dict.fromkeys((launch_request_id, launch_request_id.replace('-', '')))
        with self.board.lock:
            is_team = (self.board.sessions.get(sid) or {}).get('is_team_root')
        if is_team:
            # The current team turn can have moved on, or its live state can be
            # gone after a restart. Recover the exact first-turn ID from the ledger.
            for item in teams.list_ledger_entries(sid):
                if item['entry_kind'] == 'user' and hook_protocol.extract_leading_request_id(item['text']) == launch_request_id:
                    request_id = item['meta'].get('request_id') or request_id
                    break
        with self.board.lock:
            followup = self.board.followups.get(sid)
            if followup is not None:
                live_request_id = followup.get('client_request_id')
                if live_request_id in launch_ids:
                    request_id = live_request_id
                if not live_request_id or live_request_id == request_id:
                    followup.update(client_request_id=request_id, suppress_outbox=True, system_trigger_kind='schedule_new',
                                    input_kind='scheduled', intent_source='schedule')
        data_dir = getattr(self.board, 'data_dir', None)
        for rid in launch_ids:
            turn_triggers.bind_turn_trigger_session(rid, sid, data_dir=data_dir)
        if request_id not in launch_ids:
            # Team launchers can allocate their first turn ID independently.
            trigger = turn_triggers.load_session_triggers(sid, [launch_request_id], data_dir=data_dir)
            if launch_request_id in trigger:
                turn_triggers.record_turn_trigger(sid, request_id, trigger[launch_request_id], data_dir=data_dir)
        self._metadata(entry, target_session_id=sid, request_id=request_id)
        entry.active_sid = sid

    def _session_snapshot(self, sid, rid):
        with self.board.lock:
            task = dict(self.board.sessions.get(sid) or {})
            state = dict(self.board.followups.get(sid) or {})
        if state.get('client_request_id') != rid:
            state = {}
        return task, state

    def _transcript_result(self, sid, run):
        """Match this run and stop at the next human or automatic turn."""
        try:
            messages = transcripts.read_transcript(self.board, sid).get('messages') or ()
        except Exception as exc:
            _LOG.warning('Scheduled turn transcript unavailable (%s)', type(exc).__name__)
            return False, '', False
        matched, answer = False, ''
        marker = f'run_id="{run["run_id"]}"'
        for message in messages:
            role = message.get('role')
            text = message.get('text') or ''
            if turn_triggers.is_turn_boundary_message(message):
                if matched:
                    return matched, answer, True
                matched = bool(
                    (run.get('request_id') and message.get('request_id') == run['request_id'])
                    or (message.get('trigger') or {}).get('run_id') == run['run_id']
                    or (isinstance(text, str) and marker in text and '<tower-schedule-run' in text)
                )
            elif matched and role == 'assistant':
                meta = message.get('team_meta') or {}
                if message.get('phase') not in (None, 'final_answer'):
                    continue
                if meta.get('is_intermediate') or meta.get('kind') in ('checkpoint', 'system', 'plan', 'gate'):
                    continue
                answer = _summary(text) or answer
        return matched, answer, False

    def _turn_result(self, entry, *, recovering=False):
        run = entry.run
        sid, rid = run.get('target_session_id'), run.get('request_id')
        if not sid or not rid:
            return None, False
        task, state = self._session_snapshot(sid, rid)
        status = state.get('status')
        is_team = bool(state.get('team_turn') or teams.is_team_session(sid))
        flags = {}
        live_team = bool(state.get('team_turn') and team_orchestrator.is_team_run_active(sid))
        if is_team:
            flags = (teams.get_team_session(sid) or {}).get('state') or {}
            if (state or flags.get('turn_id') == rid) and flags.get('status') in {'running', 'paused_checkpoint'}:
                return None, True
        if live_team or status in _LIVE_FOLLOWUPS or state.get('confirmation_pending'):
            return None, True
        if status in {'failed', 'canceled'}:
            return {
                'status': 'canceled' if state.get('stopped') or status == 'canceled' else 'failed',
                'error': state.get('error'),
            }, False
        if status == 'completed':
            bridge = state.get('bridge')
            summary = _summary(getattr(bridge, 'latest_agent_text', None)) or _summary(getattr(bridge, 'latest_text', None))
            if not summary:
                _, summary, _ = self._transcript_result(sid, run)
            return self._successful_turn(run, summary, is_team, flags), False

        outbox = followup_outbox.request_status(sid, rid)
        if outbox and outbox['status'] in {'failed', 'canceled'}:
            return {'status': outbox['status'], 'error': '定时会话投递未完成'}, False

        # A native first turn may have no follow-up row. After restart always
        # corroborate an existing session with this run's transcript marker.
        launch_id = rid.removeprefix('launch_') if rid.startswith('launch_') else None
        launch_matches = bool(launch_id and (
            task.get('launch_id') == launch_id or (sid == launch_id and task.get('is_team_root'))
        ))
        if recovering or task.get('status') in {'running', 'completed', 'failed', 'canceled'}:
            matched, answer, superseded = self._transcript_result(sid, run)
            if superseded:
                if answer:
                    return self._successful_turn(run, answer, is_team, {}), False
                return {'status': 'failed', 'error': '后续会话回合已开始，无法确认本次定时回合的终态'}, False
            if matched or launch_matches:
                if task.get('status') == 'running':
                    return None, True
                if is_team and flags.get('last_turn_outcome') == 'awaiting_async':
                    return self._successful_turn(run, answer, is_team, flags), False
                ended = _message_time(task.get('completed_at') or task.get('updated_at'), 0)
                if ended >= run['started_at'] and task.get('status') in {'completed', 'failed', 'canceled'}:
                    if task.get('last_error') or task['status'] == 'failed':
                        return {'status': 'failed', 'error': task.get('last_error') or '宿主会话回合失败'}, False
                    if task['status'] == 'canceled' or task.get('last_event') in ('board_stopped', 'stopped_by_board'):
                        return {'status': 'canceled', 'error': '宿主会话回合已取消'}, False
                    return self._successful_turn(run, answer, is_team, flags), False

        return None, False

    def _successful_turn(self, run, summary, is_team, flags):
        handed_off = (
            flags.get('last_turn_outcome') == 'awaiting_async' if is_team else
            bool(schedule_store.has_active_watch(run['target_session_id'], armed_after=run['started_at']))
        )
        return {'status': 'succeeded', 'summary': summary or None, 'handed_off': handed_off}

    def _await_turn(self, entry, deadline):
        while True:
            self._check(entry)
            result, _ = self._turn_result(entry)
            if result is not None:
                return result
            self._check_deadline(entry, deadline)
            self._pause(entry)

    def _recover(self, entry):
        job, run = entry.job, entry.run
        rid = run.get('request_id') or ''
        elapsed = max(0, self.clock() - run['started_at'])
        deadline = self.monotonic() + max(0, self.turn_timeout_seconds - elapsed)
        if not run.get('target_session_id') and rid.startswith('launch_'):
            sid, pending = self._find_launch(rid.removeprefix('launch_'))
            if not sid and pending:
                sid = self._wait_launch(entry, rid.removeprefix('launch_'), deadline)
            if sid:
                self._attach_new_turn(entry, sid)
        result, live = self._turn_result(entry, recovering=True)
        if live:
            entry.active_sid = run['target_session_id']
            result = self._await_turn(entry, deadline)
        if result is None:
            result = {'status': 'failed', 'error': 'Tower 服务重启中断，未找到可恢复的执行回合'}
        if run.get('triggered_condition') and not run.get('watch_trigger'):
            if result['status'] not in ('succeeded', 'canceled'):
                result['error'] = result.get('error') or '异常联动会话未执行完成'
            if result['status'] != 'canceled':
                result['status'] = 'triggered'
        self._finish(job, run, result.pop('status'), **result)

    def _interrupt(self, sid, rid):
        if not rid:
            return
        try:
            task, state = self._session_snapshot(sid, rid)
            if not state:
                return
            if state.get('team_turn'):
                team_orchestrator.interrupt_team_session(self.board, sid)
            elif state.get('status') in _LIVE_FOLLOWUPS:
                runner = state.get('bridge')
                if callable(getattr(runner, 'interrupt', None)):
                    runner.interrupt()
                elif state.get('transport') == 'app_sidecar':
                    job_id = state.get('sidecar_job_id')
                    if not job_id or not antigravity_sidecar(self.board).cancel_unclaimed(job_id):
                        cancel_antigravity_invocation(task.get('native_session_id') or sid)
        except Exception as exc:
            _LOG.warning('Scheduled turn interruption failed (%s)', type(exc).__name__)

    def _script(self, entry):
        job, run = entry.job, entry.run
        config = job['target_config']
        while any(not future.done() for future in entry.predecessors):
            self._pause(entry)
        try:
            result = self._run_script(entry, config)
        except (_Canceled, _Stopped):
            raise
        except Exception as exc:
            if job['job_kind'] != 'async_watch':
                raise
            result = _script_error(str(exc)[:_SUMMARY_CHARS] or '异步守望探针执行失败')
        observation = result.pop('observation', None)
        if job['job_kind'] == 'async_watch':
            self._check(entry)
            meta_updates = None
            observation_summary = None
            if result['status'] == 'observed':
                cwd = config.get('cwd') or _watch_session_cwd(self.board, job['created_by_session_id'])
                try:
                    observer = watch_observer.evaluate_observation_transition
                    kwargs = dict(judge_fn=self.observation_judge, cwd=cwd, stop_event=entry.cancel)
                    if 'now' in inspect.signature(observer).parameters:
                        kwargs['now'] = self._watch_now(entry)
                    transition = observer(job, observation, **kwargs)
                except InterruptedError:
                    self._check(entry)
                    raise
                self._check(entry)
                if transition['judge_called']:
                    latest = schedule_store.get_job(job['job_id'])
                    if not latest or latest['status'] != 'active' or latest['updated_at'] != job['updated_at']:
                        self._check(entry)
                        self._finish(job, run, 'skipped', summary='裁判执行期间守望已变更',
                                     notify_status='suppressed_canceled')
                        self._bump()
                        return
                action = transition['action']
                meta_updates = transition['meta_updates']
                result['status'] = {'wake': 'triggered', 'probe_error': 'failed'}.get(action, 'succeeded')
                result.update(triggered_condition=action == 'wake', error=transition['error'])
                observation_summary = _summary('观测状态：' + observation['state_label'] + '\n' + transition['reason'])

            failed = result['status'] == 'failed'
            transient_probe = failed and getattr(watch_observer, 'is_transient_probe_error',
                lambda *a, **k: False)(result['exit_code'], stdout_tail=result['stdout_tail'],
                                      stderr_tail=result['stderr_tail'], error=result['error'] or '')
            output = (result['stdout_tail'], result['stderr_tail'])
            if failed:
                exit_code = result['exit_code'] if result['exit_code'] is not None else '未取得'
                output = (f'退出码：{exit_code}', result['error'], result['stderr_tail'], result['stdout_tail'])
            excerpt = observation['excerpt'] if observation and not failed else '\n'.join(filter(None, output))
            self._check(entry)
            current = self._record_check(entry, excerpt, meta_updates=meta_updates)
            now = self._watch_now(entry)
            expired = current and now >= current['expires_at']
            if current and not failed and schedule_store.watch_chain_state(current['root_run_id'])['remaining_wakeups'] <= 0:
                self._metadata(entry, **{key: result[key] for key in ('exit_code', 'stdout_tail', 'stderr_tail')})
                self._wake_watch(entry, 'expired', from_script=True)
                return
            if (result['status'] == 'succeeded' and not expired and current
                    and watch_observer.should_check_stagnant(current, now=now)):
                cwd = config.get('cwd') or _watch_session_cwd(self.board, job['created_by_session_id'])
                try:
                    stagnant = watch_observer.evaluate_stagnant_predicate(
                        current, excerpt, now=now, judge_fn=self.observation_judge, cwd=cwd, stop_event=entry.cancel,
                    )
                except InterruptedError:
                    self._check(entry)
                    raise
                self._check(entry)
                if stagnant['judge_called']:
                    latest = schedule_store.get_job(job['job_id'])
                    if not latest or latest['status'] != 'active' or latest['updated_at'] != current['updated_at']:
                        self._check(entry)
                        self._finish(job, run, 'skipped', summary='空转复核期间守望已变更',
                                     notify_status='suppressed_canceled')
                        self._bump()
                        return
                    updated_current = schedule_store.update_watch_stagnant_meta(
                        job['job_id'], stagnant['meta_updates'], updated_at=now,
                    )
                    if updated_current is not None:
                        current = updated_current
                    self._bump()
                if current:
                    entry.job = current
                if stagnant['action'] == 'wake':
                    result.update(status='triggered', triggered_condition=True)
                    observation_summary = _summary('空转复核唤醒：' + stagnant['reason'])
            if result['status'] != 'canceled' and (expired or result['status'] == 'triggered'):
                fields = {key: result[key] for key in ('exit_code', 'stdout_tail', 'stderr_tail')}
                if observation_summary is not None:
                    fields['summary'] = observation_summary
                self._metadata(entry, **fields)
                self._wake_watch(entry, 'expired' if expired else 'ready', from_script=True)
                return
            if (failed and current and current['status'] == 'active'
                    and current['consecutive_failures'] + 1 >= (max(current['max_consecutive_failures'], 6)
                                                             if transient_probe else current['max_consecutive_failures'])):
                self._metadata(entry, exit_code=result['exit_code'], stdout_tail=result['stdout_tail'],
                               stderr_tail=result['stderr_tail'], error=result['error'])
                self._wake_watch(entry, 'probe_error', from_script=True, final_error=result['error'],
                                 terminal_status='paused_error')
                return
        if result['status'] == 'triggered' and config.get('escalate_target'):
            self._metadata(entry, triggered_condition=True, exit_code=result['exit_code'],
                           stdout_tail=result['stdout_tail'], stderr_tail=result['stderr_tail'])
            self._queue_callback(entry, self._script_escalation)
            return
        if job['job_kind'] == 'async_watch' and transient_probe and current and current['status'] == 'active':
            interval = job.get('interval_seconds') or 30
            failures = current['consecutive_failures'] + 1
            delay = min(interval * (2 ** min(failures, 4)), 600)
            schedule_store.defer_transient_watch_probe(job['job_id'], next_run_at=self._watch_now(entry) + delay,
                                                       now=self._watch_now(entry))
        if job['job_kind'] == 'async_watch' and transient_probe and current:
            result['effective_failure_threshold'] = max(current['max_consecutive_failures'], 6)
        self._finish(job, run, result.pop('status'), **result)

    def _session_watch(self, entry):
        job, run = entry.job, entry.run
        config = job['target_config']
        self._check(entry)
        now = self._watch_now(entry)
        snapshot = session_settlement.evaluate_session_settlement(
            self.board,
            config['watch_session_id'],
            delivery_job_id=config.get('delivery_job_id'),
            wait_for_deploy=config.get('wait_for_deploy', True),
            wait_for_watches=config.get('wait_for_watches', True),
            settle_seconds=config.get('settle_seconds', 10),
            now=now,
            exclude_job_id=job['job_id'],
        )
        excerpt = session_settlement.format_settlement_excerpt(snapshot)
        self._check(entry)
        current = self._record_check(entry, excerpt)
        expired = current and now >= current['expires_at']
        if expired or snapshot['settled']:
            summary = _summary(f'会话守望状态：{snapshot["state"]} · {snapshot["reason"]}')
            self._metadata(entry, summary=summary, stdout_tail=excerpt)
            self._wake_watch(entry, 'expired' if expired else 'ready', from_script=True)
            return
        self._finish(job, run, 'succeeded', summary=_summary(snapshot['reason']), stdout_tail=excerpt)

    def _queue_callback(self, entry, callback):
        with self._lock:
            self._check(entry)
            self._enqueue(entry, self._run_execution, callback)

    def _script_escalation(self, entry):
        job, run = entry.job, entry.run
        escalation = job['target_config']['escalate_target']
        target = dict(escalation['target_config'])
        target['prompt'] += (
            f'\n\n脚本巡检退出码：{run["exit_code"]}\n'
            f'标准输出尾部：\n{run["stdout_tail"]}\n'
            f'标准错误尾部：\n{run["stderr_tail"]}'
        )
        status, fields = 'triggered', {}
        try:
            followup = self._session(entry, escalation['target_kind'], target, job['spawn_depth'] + 1)
            if followup['status'] == 'canceled':
                status = 'canceled'
            fields.update(summary=followup.get('summary'), handed_off=followup.get('handed_off'))
            if followup['status'] != 'succeeded':
                fields['error'] = followup.get('error') or '异常联动会话未执行完成'
        except (_Canceled, _Stopped):
            raise
        except Exception as exc:
            fields['error'] = str(exc)[:_SUMMARY_CHARS] or '异常联动会话执行失败'
        self._finish(job, run, status, **fields)

    def _record_check(self, entry, excerpt, *, meta_updates=None):
        job = schedule_store.record_watch_check(entry.job['job_id'], checked_at=self._watch_now(entry),
                                                excerpt=excerpt, meta_updates=meta_updates)
        if job:
            entry.job = job
        self._bump()
        return job

    def _wake_watch(self, entry, trigger, *, from_script=False, final_error=None, terminal_status='completed'):
        self._check(entry)
        target = schedule_store._followup_config(entry.job)
        sid = target.get('session_id') or entry.job.get('created_by_session_id')
        chain = schedule_store.watch_chain_state(entry.job['root_run_id'])
        now = self._watch_now(entry)
        if now >= entry.job['expires_at'] or now >= chain['expires_at']:
            trigger = 'expired' if now >= chain['expires_at'] or chain['remaining_wakeups'] <= 1 else 'stage_expired'
            terminal_status, final_error = 'completed', None
        entry.run.update(watch_trigger=trigger, error=final_error)
        body = self._build_watch_callback_payload(entry)
        pending = schedule_store.enqueue_watch_callback(
            entry.job['job_id'], run_id=entry.run['run_id'], trigger=trigger, target_session_id=sid,
            payload=body, now=now, final_error=final_error, terminal_status=terminal_status,
        )
        if pending is None:
            self._finish(entry.job, entry.run, 'failed' if trigger == 'probe_error' else 'skipped',
                         error=final_error, summary='异步守望已暂停、注销、续期或用尽唤醒预算')
            return
        entry.job, event = pending
        entry.run.update(watch_trigger=event['trigger'], triggered_condition=event['trigger'] != 'probe_error',
                         error=event['payload'].get('final_error'))
        self._bump()
        _notify_todo_sink(self.board, 'notify_watch_changed', sid, job_id=entry.job['job_id'],
                          status='callback_pending', event_kind='wakeup')
        event = schedule_store.claim_callback_event(event['event_id'], now=self._watch_now(entry))
        if event:
            if from_script:
                entry.callback_event_id = event['event_id']
                self._queue_callback(entry, lambda item: self._deliver_callback_event(item, event))
            else:
                self._deliver_callback_event(entry, event)

    def _build_watch_callback_payload(self, entry):
        job, run = entry.job, entry.run
        meta = job['watch_meta']
        target = dict(schedule_store._followup_config(job))
        base_prompt = target['prompt']
        chain = schedule_store.watch_chain_state(job['root_run_id'])
        remaining = max(0, chain['remaining_wakeups'] - int(job['status'] in ('active', 'callback_pending')))
        stage_expired = run['watch_trigger'] == 'stage_expired'
        parked = schedule_store.is_watch_parked(job)
        budget_parked = remaining <= 0 or self._watch_now(entry) >= chain['expires_at']
        context = {key: meta[key] for key in ('external_ids', 'artifact_paths', 'next_action', 'stage', 'summary')}
        context.update(root_run_id=job['root_run_id'], remaining_wakeups=remaining,
                       expires_at=job['expires_at'], watch_trigger=run['watch_trigger'],
                       chain_expires_at=chain['expires_at'], stalled_wakeups=chain['stalled_wakeups'],
                       stage_expired=stage_expired,
                       stdout_tail=run['stdout_tail'], stderr_tail=run['stderr_tail'],
                       last_check_excerpt=meta['last_check_excerpt'])
        instructions = '请沿用已提交的外部作业及产物，严禁重复提交已有外部作业。'
        if job['target_kind'] == 'session_watch':
            cfg = job['target_config']
            context.update(
                watch_session_id=cfg.get('watch_session_id'),
                delivery_job_id=cfg.get('delivery_job_id'),
            )
            instructions = '目标 Tower 会话已达到收口或阻塞态，请直接读取目标会话最新回执核对结果并推进下一步，严禁重复派发同一工单。'
        if job['target_config'].get('condition') == watch_observer.OBSERVE_CONDITION:
            verdict = meta.get('observe_last_verdict')
            context.update(observe_state=meta.get('observe_last_state'), observe_verdict=verdict,
                           observe_reason=meta.get('observe_last_reason', ''))
            if verdict == 'fallback_wake':
                instructions += '外部作业状态已变化，裁判暂不可用。请先核对实际状态，再决定下一步。'
            elif verdict == 'budget_wake':
                instructions += '本守望已用尽裁判次数。请核对原作业，并将离散 state 与易变 detail 分开。'
        elif meta.get('stagnant_last_verdict') in ('stagnant_terminal', 'stagnant_probe_error'):
            context.update(
                stagnant_verdict=meta.get('stagnant_last_verdict'),
                stagnant_reason=meta.get('stagnant_last_reason', ''),
                unchanged_checks=meta.get('unchanged_checks', 0),
            )
            instructions += '守望探针输出长时间未变化，语义复核怀疑目标已结束/阻塞或探针条件误判，请立即核对目标实际状态与探针逻辑。'
        if run['watch_trigger'] == 'probe_error':
            context.update(exit_code=run['exit_code'], error=run['error'])
            instructions += '守望探针连续故障。请根据退出码和标准错误排查脚本、运行环境或传输，再核对原外部作业状态。'
        if parked:
            context.update(paused_by=meta['paused_by'], paused_reason=meta['paused_reason'])
            instructions += ('当前守望已停靠。' + meta['paused_reason'] +
                             '。禁止自行续挂，请核对外部作业状态并向用户提交兜底报告。')
        elif budget_parked:
            reason = 'limit_expired' if self._watch_now(entry) >= chain['expires_at'] else 'limit_wakeups'
            context.update(paused_by=reason, paused_reason=schedule_store._WATCH_LIMIT_REASONS[reason])
            instructions += '整链预算已用尽，禁止自行续挂，请核对外部作业状态并向用户提交兜底报告。'
        elif stage_expired:
            instructions += ('本阶段等待已到期，整链仍有余量。请核查外部作业状态。若已进入新阶段，可续挂获取新的单段等待窗口。'
                             '若仍在原地续等，将计入空转熔断。')
        if run['watch_trigger'] == 'periodic_check':
            instructions += ('这是原会话的静默定时巡检，请使用自己的工具、技能和上下文核查外部实际状态。'
                             '若仍在等待且没有用户需要阅读的结果，回复末尾附上 '
                             '<tower-watch-still-waiting summary="简短进度" />，不要输出无意义的巡检汇报。'
                             '若已就绪、阻塞、采取了行动或需要用户介入，请正常处理或清楚汇报，禁止用继续等待标签隐藏结果。'
                             '完成等待后注销守望，或在回复末尾附上 <tower-watch-done /> 自动停止定时器。')
        if run['watch_trigger'] in ('expired', 'stage_expired', 'budget_parked') or parked or budget_parked:
            instructions += '禁止使用 <tower-watch-still-waiting> 静默标签，必须向用户提交可见的状态与下一步报告。'
        target['prompt'] += (
            '\n\n<tower-async-watch>\n' + instructions + '\n'
            + json.dumps(context, ensure_ascii=False).replace('<', '\\u003c') + '\n</tower-async-watch>'
        )
        depth = job['spawn_depth'] + (job['target_kind'] in ('script_check', 'session_watch'))
        trigger = turn_triggers.build_async_watch_trigger(
            job, run, prompt=base_prompt, context=context, remaining_wakeups=remaining,
        )
        return {
            'target_config': target, 'prompt': _marked_prompt(job, run, depth, target['prompt']),
            'display_prompt': base_prompt, 'context': context, 'excerpt': meta['last_check_excerpt'],
            'stdout_tail': run.get('stdout_tail'), 'stderr_tail': run.get('stderr_tail'), 'depth': depth,
            'system_trigger': trigger,
        }

    def _watch_callback(self, entry):
        # Legacy pre-outbox callers retain their synchronous method entry, but never wait for execution.
        event = next((e for e in schedule_store.list_callback_events() if e['run_id'] == entry.run['run_id']), None)
        if event is None:
            self._legacy_watch_callback(entry)
            return
        if event['status'] == 'pending':
            event = schedule_store.claim_callback_event(event['event_id'], now=self._watch_now(entry))
        if event and event['status'] == 'delivering':
            self._deliver_callback_event(entry, event)

    def _legacy_watch_callback(self, entry):
        payload = self._build_watch_callback_payload(entry)
        pending = schedule_store.adopt_legacy_watch_callback(
            entry.job['job_id'], run_id=entry.run['run_id'],
            target_session_id=payload['target_config'].get('session_id') or entry.job['created_by_session_id'],
            payload=payload, now=self._watch_now(entry))
        if pending:
            entry.job, event = pending
            event = schedule_store.claim_callback_event(event['event_id'], now=self._watch_now(entry))
            if event:
                self._deliver_callback_event(entry, event)

    def notify_session_idle(self, session_id):
        if session_id:
            with self._lock:
                self._idle_sessions.add(session_id)
        self._wake.set()

    def redeliver_watch_callback(self, job_id, *, allow_unarchive=False, allow_restore_worktree=False):
        job, event = schedule_store.rearm_watch_callback(
            job_id, allow_unarchive=allow_unarchive, allow_restore_worktree=allow_restore_worktree, now=self.clock())
        claimed = schedule_store.claim_callback_event(event['event_id'], now=self.clock())
        if claimed:
            self._submit_callback_event(claimed)
        self._wake.set()
        self._bump()
        return schedule_store.get_job(job_id)

    def transfer_watch_callback(self, job_id, *, target_session_id=None, new_session=False, host=None, cwd=None):
        if type(new_session) is not bool or bool(target_session_id) == bool(new_session):
            raise schedule_store.ScheduleValidationError('请选择已有目标会话或新建会话')
        if target_session_id and (host is not None or cwd is not None):
            raise schedule_store.ScheduleValidationError('已有会话转交不可指定宿主或目录')
        config = None
        if new_session:
            job = schedule_store.get_job(job_id)
            if not job:
                raise schedule_store.ScheduleValidationError('定时任务不存在', status=404)
            event = next((e for e in schedule_store.list_callback_events() if e['job_id'] == job_id
                          and e['status'] in ('pending', 'dead_letter')), None)
            target = (event or {}).get('target_session_id') or job.get('created_by_session_id')
            resolved, _ = self._resolve_callback_target(target)
            ids = list(dict.fromkeys([resolved, job.get('created_by_session_id')]))
            with self.board.lock:
                originals = [dict(self.board.sessions.get(sid) or {}) for sid in ids]
            provider = next((row.get('provider') for row in originals
                             if row.get('provider') in ('codex', 'claude', 'antigravity')), 'codex')
            candidates = [row.get('cwd') for row in originals]
            if cwd is None:
                for sid, row in zip(ids, originals):
                    record = bound_worktree(self.board, sid, native_id=row.get('native_session_id'), include_inactive=True) or {}
                    candidates.extend([record.get('worktree_path'), record.get('repo_root')])
                for sid in ids:
                    record = teams.get_team_session(sid, data_dir=getattr(self.board, 'data_dir', None), allow_migration=False) or {}
                    state, cfg = record.get('state') or {}, record.get('config') or {}
                    candidates.extend([state.get('cwd'), state.get('project_dir'), cfg.get('cwd')])
                candidates.append(job['target_config'].get('cwd'))
                cwd = next((p for p in candidates if isinstance(p, str) and Path(p).is_absolute() and Path(p).is_dir()), '')
            # Explicit transfer remains subject to launch permissions and workspace validation.
            config = schedule_store._target_config('new_session', {
                'host': provider if host is None else host,
                'cwd': cwd, 'prompt': schedule_store._followup_config(job)['prompt'],
            })
        else:
            schedule_store._session_id(target_session_id, 'target_session_id')
            if target_session_id not in self.board.sessions and not teams.is_team_session(target_session_id):
                raise schedule_store.ScheduleValidationError('目标会话不存在', status=404)
        job, event = schedule_store.transfer_watch_callback_target(
            job_id, target_session_id=target_session_id, new_session_config=config, now=self.clock())
        claimed = schedule_store.claim_callback_event(event['event_id'], now=self.clock())
        if claimed:
            self._submit_callback_event(claimed)
        self._wake.set()
        self._bump()
        return schedule_store.get_job(job_id)

    def verify_alternate_channel_ready(self, session_id, host=None):
        # Availability alone cannot prove equivalent permissions or same-session idempotency.
        return False, '备用通道未同时验证可用性、等价权限及同会话幂等接单，禁止自动切换'

    def _submit_callback_event(self, event):
        job = schedule_store.get_job(event['job_id'])
        run = schedule_store.get_run(event['run_id'])
        if not job or not run:
            schedule_store.dead_letter_watch_callback(event['event_id'], wait_reason='permanent_unreachable',
                                                     error='回调关联任务或运行记录不存在', now=self.clock())
            return
        with self._lock:
            if self._stopping.is_set():
                schedule_store.defer_watch_callback(event['event_id'], wait_reason='service_restart',
                    next_attempt_at=self.clock(), increment_attempt=False, now=self.clock())
                return
            prior = self._executions.get(run['run_id'])
            if prior and prior.future and not prior.future.done():
                schedule_store.defer_watch_callback(event['event_id'], wait_reason='session_busy',
                    next_attempt_at=self.clock() + 15, increment_attempt=False, now=self.clock())
                return
            entry = _Execution(job, run)
            entry.callback_event_id = event['event_id']
            self._executions[run['run_id']] = entry
            self._enqueue(entry, self._run_execution, self._deliver_callback_event, event)

    def _recover_callback_outbox(self):
        # Dispatch intent is NOT a receipt: turn_triggers are recorded before sending.
        # Only explicitly persisted receipt IDs, or an actual transcript turn, can ack recovery.
        for event in schedule_store.list_callback_events():
            if event['status'] != 'delivering':
                continue
            if event['payload'].get('new_session_launch_id'):
                self._recover_callback_launch(event)
                continue
            rid = event.get('delivered_request_id')
            sid = event.get('delivered_session_id') or event['target_session_id']
            run = schedule_store.get_run(event['run_id'])
            accepted = False
            if rid:
                accepted = rid in turn_triggers.load_session_triggers(sid, [rid], data_dir=getattr(self.board, 'data_dir', None))
            if not accepted and run and run.get('request_id'):
                accepted = self._transcript_result(sid, run)[0]
                if accepted:
                    rid = run['request_id']
            if accepted:
                schedule_store.ack_watch_callback(event['event_id'], target_session_id=sid, request_id=rid, now=self.clock())
            elif run and run.get('request_id'):
                # A process died after reserving the request. The outcome is unknown; never blindly resend.
                job = schedule_store.get_job(event['job_id'])
                if job:
                    self._dead_letter_callback(job, event, 'delivery_unknown', '接单结果未明，请核验原会话后重投或转交')
        schedule_store.reset_inflight_callback_events(now=self.clock())
        # Republish board-first alerts even if the previous process died between DB transition and projection.
        for event in schedule_store.list_callback_events(status='dead_letter'):
            job = schedule_store.get_job(event['job_id'])
            if job:
                self._mark_callback_unread(job, event)

    def _recover_callback_launch(self, event):
        body = event['payload']
        launch_id = body['new_session_launch_id']
        sid, state = self._find_launch(launch_id)
        runner = state.get('runner')
        error = state.get('error') or getattr(runner, 'stream_error', None)
        if sid:
            schedule_store.set_callback_target(event['event_id'], sid)
            schedule_store.ack_watch_callback(event['event_id'], target_session_id=sid,
                                              request_id='launch_' + launch_id, now=self.clock())
        elif state and not error and self.clock() - body.get('new_session_launch_started_at', 0) < 300:
            schedule_store.defer_watch_callback(event['event_id'], wait_reason='new_session_starting',
                next_attempt_at=self.clock() + 15, increment_attempt=False, now=self.clock())
        else:
            job = schedule_store.get_job(event['job_id'])
            if job:
                self._dead_letter_callback(job, event, 'delivery_unknown',
                    str(error or '新会话启动结果未明，请核验后转交'))

    def _callback_resource_guards(self, entry, event, sid, task):
        body = event['payload']
        with self.board.lock:
            archived = sid in (getattr(self.board, 'archived_sessions', {}) or {})
        if (task.get('provider') or 'codex') == 'codex' and not body.get('allow_unarchive'):
            from tatai.hosts.codex.app import _is_archived_rollout, _ARCHIVED_CODEX_THREADS
            import cli_continuations
            native = (cli_continuations.get(sid) or {}).get('active_cli_id') or task.get('native_session_id') or sid
            archived = archived or native in _ARCHIVED_CODEX_THREADS or _is_archived_rollout(native)
        record = bound_worktree(self.board, sid, native_id=task.get('native_session_id'), include_inactive=True)
        cleaned = bool(record and record.get('managed_by_tower') and record.get('status') == 'cleaned'
                       and not Path(record['worktree_path']).exists())
        flags = dict(needs_confirm_unarchive=bool(archived and not body.get('allow_unarchive')),
                     needs_confirm_restore_worktree=bool(cleaned and not body.get('allow_restore_worktree')))
        if any(flags.values()):
            schedule_store.update_callback_payload(event['event_id'], flags)
            reason = 'archived_needs_confirm' if flags['needs_confirm_unarchive'] else 'worktree_cleaned_needs_confirm'
            errors = []
            if flags['needs_confirm_unarchive']:
                errors.append('目标会话或宿主线程已归档，需要确认后恢复')
            if flags['needs_confirm_restore_worktree']:
                errors.append('托管工作区已回收，需要确认后恢复')
            self._dead_letter_callback(entry.job, event, reason, '；'.join(errors))
            return False, archived, record
        return True, archived, record

    def _resolve_callback_target(self, sid):
        team = teams.is_team_session(sid)
        if not team:
            owner = teams.root_for_worker_session(sid)
            if owner and teams.is_team_session(owner):
                sid, team = owner, True
        if not team:
            sid = teams.resolve_single_model_target(sid) or sid
        if team and sid not in self.board.sessions:
            record = teams.get_team_session(sid, data_dir=getattr(self.board, 'data_dir', None), allow_migration=False)
            if record:
                state, cfg = record.get('state') or {}, record.get('config') or {}
                with self.board.lock:
                    self.board.sessions.setdefault(sid, {
                        'session_id': sid, 'is_team_root': True, 'provider': 'team',
                        'status': 'running' if state.get('status') == 'running' else 'completed',
                        'cwd': state.get('cwd') or state.get('project_dir') or cfg.get('cwd') or '',
                        'title': cfg.get('name') or '协同会话', 'updated_at': record.get('updated_at') or self.clock(),
                    })
        return sid, team

    def _mark_callback_unread(self, job, event):
        with self.board.lock:
            # Running sessions must also show pending callbacks; do not suppress the fallback.
            for sid in {event['target_session_id'], job.get('created_by_session_id')}:
                if not sid:
                    continue
                task = self.board.sessions.get(sid)
                if task is None:
                    task = self.board.sessions.setdefault(sid, {
                        'session_id': sid, 'provider': 'unknown', 'status': 'completed', 'title': '回调待处理',
                    })
                task.update(app_unread=True, updated_at=max(task.get('updated_at') or 0, self.clock()),
                            last_activity_at=max(task.get('last_activity_at') or 0, self.clock()))
        persist_observed(self.board)
        self._bump()

    def _dead_letter_callback(self, job, event, reason, error):
        result = schedule_store.dead_letter_watch_callback(event['event_id'], wait_reason=reason,
                                                           error=error, now=self.clock())
        if not result:
            return
        self._mark_callback_unread(job, result)
        status = 'disabled'
        if result['payload'].get('feishu_notify_status') is None:
            try:
                factory = getattr(self.board, 'feishu_service', None)
                service = factory() if callable(factory) else None
                send = getattr(service, 'send_schedule_notice', None)
                if callable(send):
                    run = schedule_store.get_run(event['run_id']) or {}
                    run = dict(run, status='callback_dead_letter', notify_status=None,
                               error=error, summary=result['payload'].get('excerpt') or '',
                               target_session_id=result['target_session_id'], callback_event_id=result['event_id'])
                    quiet = job.get('quiet_hours')
                    silent = bool(quiet and quiet['action'] == 'silent' and schedule_cron.is_in_quiet_hours(
                        self.clock(), quiet, job.get('timezone')))
                    status = send(job, run, auto_paused=True, quiet_silent=silent)
            except Exception:
                status = 'failed'
            schedule_store.update_callback_payload(event['event_id'], {'feishu_notify_status': status})
        self._bump()

    def _retry_callback(self, entry, event, error, *, reason='channel_unavailable'):
        attempts = event['attempt_count'] + 1
        if attempts >= event['max_attempts']:
            schedule_store.defer_watch_callback(event['event_id'], wait_reason=reason, next_attempt_at=None,
                                                error=error, now=self.clock())
            self._dead_letter_callback(entry.job, event, 'retry_exhausted', error)
        else:
            delay = (10, 30, 120, 300)[min(attempts - 1, 3)]
            schedule_store.defer_watch_callback(event['event_id'], wait_reason=reason,
                next_attempt_at=self.clock() + delay, error=error, now=self.clock())
            self._bump()

    def _deliver_callback_event(self, entry, event):
        self._check(entry)
        current = schedule_store.get_callback_event(event['event_id'])
        if not current or current['status'] != 'delivering':
            return
        event = current
        body = event['payload']
        entry.callback_event_id = event['event_id']
        rid = 'watch_' + event['event_id']
        sid, team = self._resolve_callback_target(event['target_session_id'])
        schedule_store.set_callback_target(event['event_id'], sid)
        event['target_session_id'] = sid
        entry.run.update(watch_trigger=event['trigger'], error=body.get('final_error'))
        self._metadata(entry, target_session_id=sid)
        try:
            if body.get('new_session_config'):
                # Explicit new-session transfer uses the normal validated launcher, but not _await_turn.
                config = dict(body['new_session_config'], prompt=body['prompt'])
                launch_id = body.get('new_session_launch_id')
                if launch_id:
                    sid, state = self._find_launch(launch_id)
                    if not sid:
                        self._recover_callback_launch(event)
                        return
                    self._metadata(entry, request_id='launch_' + launch_id)
                    self._attach_new_turn(entry, sid)
                else:
                    launched = self._launch_session(entry, config, body['prompt'], self.monotonic() + 30,
                                                    body['system_trigger'], body['display_prompt'])
                    if launched is False:
                        schedule_store.defer_watch_callback(event['event_id'], wait_reason='new_session_starting',
                            next_attempt_at=self.clock() + 15, increment_attempt=False, now=self.clock())
                        self._bump()
                        return
                sid, rid = entry.run['target_session_id'], entry.run['request_id']
                schedule_store.set_callback_target(event['event_id'], sid)
            else:
                with self.board.lock:
                    task = dict(self.board.sessions.get(sid) or {})
                    archived = sid in (getattr(self.board, 'archived_sessions', {}) or {})
                allowed, archived, record = self._callback_resource_guards(entry, event, sid, task)
                if not allowed:
                    return
                if not task or task.get('provider') in ('trae', 'unknown'):
                    self._dead_letter_callback(entry.job, event, 'permanent_unreachable', '目标会话不存在或不支持主动追问')
                    return
                provider = task.get('provider') or 'codex'
                admission = team_orchestrator.team_admission_state(sid) if team else 'not_team'
                with self.board.lock:
                    pending_turn = dict(self.board.followups.get(sid) or {})
                human_input = (any(task.get(key) for key in ('needs_input', 'desktop_awaiting_question', 'confirmation_pending'))
                               or pending_turn.get('confirmation_pending') or pending_turn.get('status') == 'needs_approval')
                if admission == 'paused_checkpoint' or human_input:
                    self._dead_letter_callback(entry.job, event, 'checkpoint_blocked', '目标会话停在人工检查点或等待确认')
                    return
                if admission == 'disabled':
                    self._dead_letter_callback(entry.job, event, 'permanent_unreachable', '目标编队已停用')
                    return
                if admission == 'stale_running':
                    self._retry_callback(entry, event, '编队运行记录过期，未发现活跃执行器')
                    return
                with self.board.lock:
                    busy = session_busy(self.board, sid)
                if busy or admission == 'running' or (team and team_orchestrator.is_team_run_active(sid)):
                    schedule_store.defer_watch_callback(event['event_id'], wait_reason='session_busy',
                        next_attempt_at=self.clock() + 15, increment_attempt=False, now=self.clock())
                    self._bump()
                    return
                delivery_busy = self._worktree_delivery_busy(sid, candidate_watch_job=entry.job)
                if delivery_busy:
                    schedule_store.defer_watch_callback(event['event_id'], wait_reason='worktree_delivery_busy',
                        next_attempt_at=self.clock() + 15, increment_attempt=False, now=self.clock())
                    self._bump()
                    return
                with worktree_gc_admission(self.board, sid):
                    if self._worktree_delivery_busy(sid, candidate_watch_job=entry.job):
                        schedule_store.defer_watch_callback(event['event_id'], wait_reason='worktree_delivery_busy',
                            next_attempt_at=self.clock() + 15, increment_attempt=False, now=self.clock())
                        self._bump()
                        return
                    latest = schedule_store.get_callback_event(event['event_id'])
                    if not latest or latest['status'] != 'delivering':
                        return
                    # Recheck BOTH resource guards under GC admission, including the native Codex thread.
                    allowed, archived, record = self._callback_resource_guards(entry, event, sid, task)
                    if not allowed:
                        return
                    if (record and record.get('managed_by_tower') and record.get('status') == 'cleaned'
                            and not Path(record['worktree_path']).exists()):
                        if not restore_cleaned_worktree_cwd(self.board, sid, record=record):
                            raise _TurnFailed('恢复工作目录失败')
                    if archived and body.get('allow_unarchive'):
                        unarchive = getattr(self.board, 'set_archived', None)
                        if callable(unarchive):
                            unarchive(sid, False)
                        else:
                            with self.board.lock:
                                self.board.archived_sessions.pop(sid, None)
                            persist_observed(self.board)
                    cfg = dict(body['target_config'], session_id=sid)
                    accepted = (self._start_team(entry, sid, body['prompt'], rid, body['system_trigger'], body['display_prompt'])
                                if team else self._start_host(entry, sid, provider, cfg, body['prompt'], rid,
                                                            body['system_trigger'], body['display_prompt']))
                    if not accepted:
                        state = team_orchestrator.team_admission_state(sid) if team else 'not_team'
                        if state == 'paused_checkpoint':
                            self._dead_letter_callback(entry.job, event, 'checkpoint_blocked', '目标编队进入人工检查点')
                            return
                        if state == 'stale_running' or (team and state == 'idle'):
                            self._retry_callback(entry, event, '编队暂未接受回调')
                            return
                        schedule_store.defer_watch_callback(event['event_id'], wait_reason='session_busy',
                            next_attempt_at=self.clock() + 15, increment_attempt=False, now=self.clock())
                        self._bump()
                        return
                    rid = entry.run.get('request_id') or rid
            # This ack ends scheduler ownership. The business turn can run for hours without being killed.
            schedule_store.ack_watch_callback(event['event_id'], target_session_id=sid, request_id=rid, now=self.clock())
            entry.run.update(schedule_store.get_run(event['run_id']) or {})
            self._bump()
        except _Canceled:
            if not entry.active_sid:
                schedule_store.cancel_job_callbacks(entry.job['job_id'], reason='canceled', now=self.clock())
            raise
        except _Stopped:
            # Never interrupt an already admitted watch business turn.
            latest = schedule_store.get_callback_event(event['event_id']) or event
            if latest['payload'].get('new_session_launch_id'):
                self._recover_callback_launch(latest)
            elif entry.run.get('request_id'):
                self._dead_letter_callback(entry.job, event, 'delivery_unknown', '调度中断，接单结果需要核验')
            else:
                schedule_store.defer_watch_callback(event['event_id'], wait_reason='service_restart',
                    next_attempt_at=self.clock(), increment_attempt=False, now=self.clock())
            raise
        except Exception as exc:
            error = str(exc)[:_SUMMARY_CHARS] or '回调通道不可用'
            # Synchronous dispatch failures did not ack; clear the reservation for a safe retry of this same event.
            entry.active_sid = ''
            if entry.run.get('request_id'):
                self._metadata(entry, request_id=None)
            if 'archived' in error.lower() and not body.get('allow_unarchive'):
                self._dead_letter_callback(entry.job, event, 'archived_needs_confirm', error)
            elif body.get('new_session_config') and (schedule_store.get_callback_event(event['event_id']) or {}).get('payload', {}).get('new_session_launch_id'):
                self._dead_letter_callback(entry.job, event, 'delivery_unknown', error)
            else:
                self.verify_alternate_channel_ready(sid)
                self._retry_callback(entry, event, error)

    def _run_script(self, entry, config):
        job_id = entry.job['job_id']
        script_type = config['script_type']
        source = schedule_store.read_managed_script(job_id, script_type)
        if source is None:
            raise _TurnFailed('托管巡检脚本不存在')
        cwd = Path(paths.DATA_DIR) / 'schedules' / 'scripts' / job_id
        if config.get('cwd'):
            custom_cwd = config['cwd']
            if (not isinstance(custom_cwd, str) or '\0' in custom_cwd
                    or not Path(custom_cwd).is_absolute() or not Path(custom_cwd).is_dir()):
                raise _TurnFailed('脚本工作目录不存在')
            cwd = Path(custom_cwd)
        expires_at = entry.job['expires_at']
        return _execute_script(
            entry.job['job_kind'], config, source, cwd=cwd, env=_script_environment(entry.job, entry.run),
            timeout=config['timeout_seconds'],
            cancel=entry.cancel, check=lambda: self._check(entry),
            expired=(lambda: self._watch_now(entry) >= expires_at) if expires_at is not None else None,
        )
