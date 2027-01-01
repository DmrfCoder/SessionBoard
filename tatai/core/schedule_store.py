"""SQLite task and run ledger for Tower-native schedules."""

import ast
from contextlib import closing, contextmanager
from datetime import datetime
import errno
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import threading
import time

from tatai import paths
from tatai.core import schedule_cron, watch_observer
from tatai.storage.conn_pool import acquire_connection
from tatai.storage.wal_keeper import ensure_wal_keeper, is_schema_initialized, mark_schema_initialized

_JOB_ID = re.compile(r'sched_[0-9a-f]{12}')
_SESSION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
_ROOT_RUN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
_SCRIPT_TYPES = {'sh': 'sh', 'shell': 'sh', 'py': 'py', 'python': 'py'}
_MAX_SCRIPT_SIZE = 128 * 1024
_SCHEDULE_KINDS = ('once', 'cron', 'interval')
_TARGET_KINDS = ('session_followup', 'new_session', 'script_check', 'session_watch')
_WATCH_ESCALATING_KINDS = ('script_check', 'session_watch')
_JOB_KINDS = ('schedule', 'async_watch')
_WATCH_FIELDS = {'watch_meta', 'ttl_seconds', 'chain_ttl_seconds', 'max_wakeups', 'dedupe_key'}
DEFAULT_WATCH_TTL_SECONDS = 14400
DEFAULT_CHAIN_TTL_SECONDS = 28800
DEFAULT_WATCH_MAX_WAKEUPS = 8
DEFAULT_PERIODIC_WATCH_BACKOFF = (180, 300, 600)
DEFAULT_PERIODIC_WATCH_INTERVAL = 180
DEFAULT_PERIODIC_WATCH_MAX_WAKEUPS = 24
MAX_PERIODIC_WATCH_WAKEUPS = 48
DEFAULT_EXTEND_SECONDS = 14400
_MAX_WATCH_TTL_SECONDS = 86400
_WATCH_LIMIT_REASONS = {
    'limit_expired': '异步守望因果链已达截止时间，已停靠，等待手动续期',
    'limit_wakeups': '异步守望因果链的唤醒预算已耗尽，已停靠，等待手动续期',
    'limit_stalled': '异步守望连续原地续等，已停靠，等待手动续期',
}
_JOB_STATUSES = ('active', 'paused', 'paused_error', 'callback_pending', 'completed')
_TERMINAL_RUNS = ('succeeded', 'failed', 'skipped', 'missed', 'triggered', 'canceled')
_RUN_FIELDS = frozenset({
    'target_session_id', 'request_id', 'exit_code', 'triggered_condition', 'summary',
    'stdout_tail', 'stderr_tail', 'error', 'notify_status',
})
_JOB_FIELDS = frozenset({
    'name', 'enabled', 'schedule_kind', 'run_at', 'cron_expr', 'interval_seconds', 'timezone',
    'misfire_policy', 'misfire_grace_seconds', 'overlap_policy', 'quiet_hours', 'target_kind',
    'target_config', 'notify_policy', 'max_consecutive_failures', 'created_by_session_id', 'spawn_depth', 'job_kind',
})
_DB_INIT_LOCK = threading.Lock()
_IDLE_DEFER_REASONS = ('session_busy', 'worktree_delivery_busy')
_PENDING_WATCH_WAKEUP = "status = 'running' AND watch_trigger IS NOT NULL AND request_id IS NULL"

_WATCH_COLUMNS = {
    'job_kind': "TEXT NOT NULL DEFAULT 'schedule' CHECK(job_kind IN ('schedule', 'async_watch'))",
    'watch_meta_json': 'TEXT',
    'root_run_id': 'TEXT',
    'expires_at': 'REAL',
    'max_wakeups': 'INTEGER',
    'wakeup_count': 'INTEGER NOT NULL DEFAULT 0',
    'dedupe_key': 'TEXT',
}
_WATCH_CHAIN_COLUMNS = {
    'last_stage_sig': 'TEXT',
    'stalled_wakeups': 'INTEGER NOT NULL DEFAULT 0',
}
_SCHEDULE_JOBS_COLUMNS = f"""
    job_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
    status TEXT NOT NULL CHECK(status IN ('active', 'paused', 'paused_error', 'callback_pending', 'completed')),
    schedule_kind TEXT NOT NULL CHECK(schedule_kind IN ('once', 'cron', 'interval')),
    run_at REAL,
    cron_expr TEXT,
    interval_seconds INTEGER,
    timezone TEXT NOT NULL,
    misfire_policy TEXT NOT NULL CHECK(misfire_policy IN ('run_once', 'run_latest', 'skip')),
    misfire_grace_seconds INTEGER NOT NULL,
    overlap_policy TEXT NOT NULL CHECK(overlap_policy IN ('queue', 'skip', 'cancel_prev')),
    quiet_hours_json TEXT,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('session_followup', 'new_session', 'script_check', 'session_watch')),
    target_config_json TEXT NOT NULL,
    notify_policy TEXT NOT NULL CHECK(notify_policy IN ('always', 'on_trigger', 'on_error', 'never')),
    max_consecutive_failures INTEGER NOT NULL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_by_session_id TEXT,
    spawn_depth INTEGER NOT NULL DEFAULT 0,
    next_run_at REAL,
    last_run_at REAL,
    last_run_status TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    {', '.join(f'{name} {definition}' for name, definition in _WATCH_COLUMNS.items())}
"""
_SCHEDULE_JOBS_INDEXES = """
CREATE INDEX IF NOT EXISTS schedule_jobs_due ON schedule_jobs(status, next_run_at);
CREATE INDEX IF NOT EXISTS schedule_jobs_creator ON schedule_jobs(created_by_session_id);
CREATE INDEX IF NOT EXISTS schedule_jobs_kind ON schedule_jobs(job_kind, status);
CREATE INDEX IF NOT EXISTS schedule_jobs_root ON schedule_jobs(root_run_id);
CREATE UNIQUE INDEX IF NOT EXISTS schedule_jobs_watch_dedupe
    ON schedule_jobs(created_by_session_id, dedupe_key)
    WHERE job_kind = 'async_watch' AND status IN ('active', 'paused', 'paused_error', 'callback_pending');
"""
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS schedule_jobs (
{_SCHEDULE_JOBS_COLUMNS}
);
CREATE INDEX IF NOT EXISTS schedule_jobs_due ON schedule_jobs(status, next_run_at);
CREATE INDEX IF NOT EXISTS schedule_jobs_creator ON schedule_jobs(created_by_session_id);
CREATE TABLE IF NOT EXISTS schedule_runs (
    run_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES schedule_jobs(job_id) ON DELETE CASCADE,
    scheduled_for REAL NOT NULL,
    trigger_source TEXT NOT NULL CHECK(trigger_source IN ('scheduled', 'misfire', 'manual')),
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK(status IN ('running', 'succeeded', 'failed', 'skipped', 'missed', 'triggered', 'canceled')),
    started_at REAL NOT NULL,
    finished_at REAL,
    duration_ms INTEGER,
    target_session_id TEXT,
    request_id TEXT,
    exit_code INTEGER,
    triggered_condition INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    stdout_tail TEXT,
    stderr_tail TEXT,
    error TEXT,
    notify_status TEXT,
    watch_trigger TEXT
);
CREATE INDEX IF NOT EXISTS schedule_runs_job ON schedule_runs(job_id, started_at DESC);
CREATE INDEX IF NOT EXISTS schedule_runs_status ON schedule_runs(status, started_at);
"""

# Keep the chain limits and consumption ledger when a user deletes a watch.
_WATCH_SCHEMA = """
CREATE INDEX IF NOT EXISTS schedule_jobs_kind ON schedule_jobs(job_kind, status);
CREATE INDEX IF NOT EXISTS schedule_jobs_root ON schedule_jobs(root_run_id);
CREATE UNIQUE INDEX IF NOT EXISTS schedule_jobs_watch_dedupe
    ON schedule_jobs(created_by_session_id, dedupe_key)
    WHERE job_kind = 'async_watch' AND status IN ('active', 'paused', 'paused_error', 'callback_pending');
CREATE TABLE IF NOT EXISTS schedule_watch_chains (
    root_run_id TEXT PRIMARY KEY,
    expires_at REAL NOT NULL,
    max_wakeups INTEGER NOT NULL,
    wakeup_count INTEGER NOT NULL DEFAULT 0
);
"""


_CALLBACK_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_callback_outbox (
    event_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    job_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    root_run_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    target_session_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'delivering', 'delivered', 'dead_letter', 'canceled')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    next_attempt_at REAL,
    wait_reason TEXT NOT NULL DEFAULT '',
    last_error TEXT,
    delivered_request_id TEXT,
    delivered_session_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    delivered_at REAL
);
CREATE INDEX IF NOT EXISTS schedule_callback_due ON schedule_callback_outbox(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS schedule_callback_job ON schedule_callback_outbox(job_id, created_at DESC);
CREATE INDEX IF NOT EXISTS schedule_callback_target ON schedule_callback_outbox(target_session_id, status);
"""


class ScheduleValidationError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class WatchStalledError(ScheduleValidationError):
    """Registration was rejected after persisting the watch circuit breaker."""

    def __init__(self, reason):
        super().__init__(reason, status=409)


def is_periodic_watch(job) -> bool:
    return (job.get('job_kind') == 'async_watch'
            and job.get('target_kind') == 'session_followup'
            and job.get('schedule_kind') == 'interval')


def _choose(value, choices, field):
    if value not in choices:
        raise ScheduleValidationError(f'{field} 必须是 {", ".join(choices)} 之一')
    return value


def _required_text(value, field, *, maximum=None):
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise ScheduleValidationError(f'{field} 必须为非空文本')
    if maximum is not None and len(value.strip()) > maximum:
        raise ScheduleValidationError(f'{field} 最多 {maximum} 字')
    return value


def _integer(value, field, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ScheduleValidationError(f'{field} 必须是 {lower}–{upper} 之间的整数')
    return value


def _session_id(value, field):
    if not isinstance(value, str) or not _SESSION_ID.fullmatch(value):
        raise ScheduleValidationError(f'{field} 必须为合法的会话 ID')
    return value


def _timestamp(value, zone):
    try:
        if isinstance(value, str):
            converted = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
            if converted.tzinfo is None:
                converted = converted.replace(tzinfo=zone)
            value = converted.timestamp()
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError
        datetime.fromtimestamp(value, zone)
        return float(value)
    except (ValueError, OSError, OverflowError) as exc:
        raise ScheduleValidationError('run_at 必须为有效的 Unix 秒时间戳或 ISO 日期时间') from exc


def _script_type(value):
    if not isinstance(value, str) or value not in _SCRIPT_TYPES:
        raise ScheduleValidationError('script_type 必须为 sh 或 py')
    return _SCRIPT_TYPES[value]


def _script_bytes(content):
    if not isinstance(content, str):
        raise ScheduleValidationError('脚本内容必须为 UTF-8 文本')
    try:
        data = content.encode('utf-8')
    except UnicodeError as exc:
        raise ScheduleValidationError('脚本内容必须为 UTF-8 文本') from exc
    if len(data) > _MAX_SCRIPT_SIZE:
        raise ScheduleValidationError('脚本大小不得超过 128 KB')
    return data


def _validate_script(content, script_type, *, is_watch):
    data = _script_bytes(content)
    if script_type == 'sh':
        try:
            result = subprocess.run(['/bin/sh', '-n'], input=data, capture_output=True, timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise ScheduleValidationError('Shell 脚本语法检查超时') from exc
        if result.returncode:
            detail = result.stderr.decode('utf-8', errors='replace').strip()[:400]
            raise ScheduleValidationError(f'Shell 脚本语法错误：{detail or result.returncode}')
        if is_watch:
            try:
                watch_observer.validate_shell_watch_script(content)
            except ValueError as exc:
                raise ScheduleValidationError(str(exc)) from exc
        return
    try:
        compile(content, 'check.py', 'exec')
        if is_watch:
            tree = ast.parse(content, filename='check.py')
    except SyntaxError as exc:
        raise ScheduleValidationError(f'Python 脚本语法错误（第 {exc.lineno} 行）：{exc.msg}') from exc
    except RecursionError as exc:
        raise ScheduleValidationError('Python 脚本语法嵌套过深') from exc
    if not is_watch:
        return

    nodes = list(ast.walk(tree))
    subprocess_calls = {'run', 'Popen', 'call', 'check_call', 'check_output'}
    modules, calls, pipes, devnulls = {'subprocess'}, {}, {'PIPE'}, {'DEVNULL'}
    for node in nodes:
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == 'subprocess')
        elif isinstance(node, ast.ImportFrom) and node.module == 'subprocess' and not node.level:
            calls.update({alias.asname or alias.name: alias.name for alias in node.names
                          if alias.name in subprocess_calls})
            pipes.update(alias.asname or alias.name for alias in node.names if alias.name == 'PIPE')
            devnulls.update(alias.asname or alias.name for alias in node.names if alias.name == 'DEVNULL')

    def subprocess_attr(node, names):
        return (isinstance(node, ast.Attribute) and node.attr in names
                and isinstance(node.value, ast.Name) and node.value.id in modules)

    def captures_stderr(keyword):
        value = keyword.value
        return (keyword.arg == 'capture_output' and isinstance(value, ast.Constant) and value.value is True
                or keyword.arg == 'stderr' and (
                    isinstance(value, ast.Name) and value.id in pipes or subprocess_attr(value, {'PIPE'})
                ))

    invocations = [node for node in nodes if isinstance(node, ast.Call)
                   and (subprocess_attr(node.func, subprocess_calls)
                        or isinstance(node.func, ast.Name) and node.func.id in calls)]
    if any(keyword.arg == 'stderr'
           and (subprocess_attr(keyword.value, {'DEVNULL'})
                or isinstance(keyword.value, ast.Name) and keyword.value.id in devnulls)
           for node in invocations for keyword in node.keywords):
        raise ScheduleValidationError('异步守望不得将子进程 stderr 丢弃到 DEVNULL，请保留并透传错误输出')

    discards = {node.value for node in nodes if isinstance(node, ast.Expr)}
    if any((isinstance(node, ast.Attribute) and node.attr == 'stderr' and isinstance(node.ctx, ast.Load))
           or (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == 'communicate' and node not in discards) for node in nodes):
        return
    if any(captures_stderr(keyword) for node in invocations
           if (subprocess_attr(node.func, {'run', 'Popen'})
               or isinstance(node.func, ast.Name) and calls.get(node.func.id) in {'run', 'Popen'})
           for keyword in node.keywords):
        raise ScheduleValidationError('异步守望捕获了子进程 stderr，请读取并透传 stderr，或通过 communicate() 接收后输出')


def _target_config(kind, value):
    if not isinstance(value, dict):
        raise ScheduleValidationError('target_config 必须为对象')
    config = dict(value)
    if kind == 'session_followup':
        _session_id(config.get('session_id'), 'session_id')
        _required_text(config.get('prompt'), 'prompt')
    elif kind == 'new_session':
        _choose(config.get('host'), ('codex', 'claude', 'antigravity', 'trae'), 'host')
        cwd = _required_text(config.get('cwd'), 'cwd')
        if not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise ScheduleValidationError('cwd 必须为存在的绝对目录')
        _required_text(config.get('prompt'), 'prompt')
    elif kind == 'session_watch':
        allowed = {'watch_session_id', 'delivery_job_id', 'wait_for_deploy', 'wait_for_watches',
                   'settle_seconds', 'escalate_target'}
        extra = config.keys() - allowed
        if extra:
            raise ScheduleValidationError(f'session_watch 包含未知配置字段 {next(iter(extra))!r}')
        config['watch_session_id'] = _session_id(config.get('watch_session_id'), 'watch_session_id')
        delivery_job_id = config.get('delivery_job_id')
        if delivery_job_id is None or delivery_job_id == '':
            config.pop('delivery_job_id', None)
        else:
            config['delivery_job_id'] = _check_job_id(delivery_job_id)
        for key in ('wait_for_deploy', 'wait_for_watches'):
            val = config.get(key, True)
            if type(val) is not bool:
                raise ScheduleValidationError(f'{key} 必须为布尔值')
            config[key] = val
        config['settle_seconds'] = _integer(config.get('settle_seconds', 10), 'settle_seconds', 0, 300)
        escalate = config.get('escalate_target')
        if not isinstance(escalate, dict):
            raise ScheduleValidationError('会话守望必须配置 session_followup 联动目标')
        escalate_kind = _choose(escalate.get('target_kind'), ('session_followup',), 'escalate_target.target_kind')
        config['escalate_target'] = {
            **escalate, 'target_config': _target_config(escalate_kind, escalate.get('target_config')),
        }
    else:
        cwd = config.get('cwd')
        if cwd is None or cwd == '':
            config.pop('cwd', None)
        elif (not isinstance(cwd, str) or '\0' in cwd
              or not Path(cwd).is_absolute() or not Path(cwd).is_dir()):
            raise ScheduleValidationError('cwd 必须为存在的绝对目录，且不含空字符')
        config['script_type'] = _script_type(config.get('script_type'))
        config['timeout_seconds'] = _integer(config.get('timeout_seconds', 60), 'timeout_seconds', 5, 600)
        condition = config.get('condition', 'exit_nonzero')
        condition = _choose(condition, ('exit_zero', 'exit_nonzero', 'nonzero_exit', 'stdout_regex', 'stderr_regex',
                                        'output_regex', watch_observer.OBSERVE_CONDITION),
                            'condition')
        config['condition'] = 'exit_nonzero' if condition == 'nonzero_exit' else condition
        pattern = config.get('pattern')
        if condition == watch_observer.OBSERVE_CONDITION:
            if pattern is not None and pattern != '':
                raise ScheduleValidationError('observe 条件不接受 pattern')
            config.pop('pattern', None)
        elif pattern is not None or config['condition'] not in ('exit_zero', 'exit_nonzero'):
            _required_text(pattern, 'pattern')
            try:
                re.compile(pattern)
            except (re.error, OverflowError, RecursionError) as exc:
                raise ScheduleValidationError(f'pattern 不是有效的正则表达式：{exc}') from exc
        escalate = config.get('escalate_target')
        if escalate is not None:
            if not isinstance(escalate, dict):
                raise ScheduleValidationError('escalate_target 必须为对象')
            escalate_kind = _choose(escalate.get('target_kind'), _TARGET_KINDS[:2], 'escalate_target.target_kind')
            config['escalate_target'] = {
                **escalate, 'target_config': _target_config(escalate_kind, escalate.get('target_config')),
            }
    try:
        json.dumps(config, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ScheduleValidationError('target_config 必须可序列化为 JSON') from exc
    return config


def _validate_timing(data, patch, existing, now):
    kind = data['schedule_kind']
    try:
        zone, data['timezone'] = schedule_cron.resolve_timezone(data.get('timezone'))
        data['quiet_hours'] = schedule_cron.validate_quiet_hours(data.get('quiet_hours'))
        if 'delay_seconds' in patch and (kind != 'once' or 'run_at' in patch):
            raise ScheduleValidationError('delay_seconds 仅用于 once，且不可与 run_at 同时填写')
        if kind == 'once':
            value = data.get('run_at')
            if 'delay_seconds' in patch:
                value = now + _integer(patch['delay_seconds'], 'delay_seconds', 0, 3153600000)
            data['run_at'] = _timestamp(value, zone)
            new_time = existing is None or existing['schedule_kind'] != kind or bool({'run_at', 'delay_seconds'} & patch.keys())
            if new_time and data['run_at'] <= now - 60:
                raise ScheduleValidationError('run_at 必须晚于当前时间前 60 秒')
        elif kind == 'cron':
            schedule_cron.validate_cron(data.get('cron_expr'))
            data['cron_expr'] = ' '.join(data['cron_expr'].split())
            if schedule_cron.next_cron_time(data['cron_expr'], now, data['timezone']) is None:
                raise ScheduleValidationError('Cron 表达式没有有效触发时间')
        else:
            lower, upper = (30, 3600) if data.get('job_kind') == 'async_watch' else (60, 31536000)
            data['interval_seconds'] = _integer(data.get('interval_seconds'), 'interval_seconds', lower, upper)
    except (ValueError, OverflowError, OSError) as exc:
        if isinstance(exc, ScheduleValidationError):
            raise
        raise ScheduleValidationError(str(exc)) from exc

    timing_field = {'once': 'run_at', 'cron': 'cron_expr', 'interval': 'interval_seconds'}[kind]
    for field in ('run_at', 'cron_expr', 'interval_seconds'):
        if field != timing_field:
            if patch.get(field) is not None:
                raise ScheduleValidationError(f'{kind} 定时任务不接受 {field}')
            data[field] = None


def _root_id(value):
    if not isinstance(value, str) or not _ROOT_RUN_ID.fullmatch(value):
        raise ScheduleValidationError('root_run_id 必须为合法的因果链 ID')
    return value


def _watch_metadata(value, previous):
    text_fields = ('summary', 'stage', 'next_action', 'parent_job_id', 'parent_run_id')
    list_fields = ('external_ids', 'artifact_paths')
    if not isinstance(value, dict) or value.keys() - set(text_fields + list_fields + (
            'handoff_at', 'backoff_intervals', 'inspector_role_id', 'disable_light_inspector')):
        raise ScheduleValidationError('watch_meta 包含无效字段')
    meta = dict(previous or {})
    if 'inspector_role_id' in value:
        role_id = value['inspector_role_id']
        if role_id is not None:
            if not isinstance(role_id, str) or '\n' in role_id or '\r' in role_id:
                raise ScheduleValidationError('watch_meta.inspector_role_id 必须为无换行的字符串')
            role_id = role_id.strip()
            if len(role_id) > 64:
                raise ScheduleValidationError('watch_meta.inspector_role_id 长度不得超过 64')
        meta['inspector_role_id'] = role_id or None
    else:
        meta.setdefault('inspector_role_id', None)
    if 'disable_light_inspector' in value:
        if type(value['disable_light_inspector']) is not bool:
            raise ScheduleValidationError('watch_meta.disable_light_inspector 必须为布尔值')
        meta['disable_light_inspector'] = value['disable_light_inspector']
    else:
        meta.setdefault('disable_light_inspector', False)
    if 'backoff_intervals' in value:
        intervals = value['backoff_intervals']
        if not isinstance(intervals, list) or not 1 <= len(intervals) <= 8:
            raise ScheduleValidationError('watch_meta.backoff_intervals 必须为 1..8 项列表')
        meta['backoff_intervals'] = [_integer(item, 'backoff_intervals', 30, 3600) for item in intervals]
    meta['recent_checks'] = list(meta.get('recent_checks') or [])[-20:]
    if 'handoff_at' in value:
        handoff_at = value['handoff_at']
        if type(handoff_at) not in (int, float) or not 0 <= handoff_at < math.inf:
            raise ScheduleValidationError('watch_meta.handoff_at 必须为非负时间戳')
        meta['handoff_at'] = handoff_at
    for key in text_fields:
        if key in value:
            meta[key] = _required_text(value[key], f'watch_meta.{key}').strip()
        else:
            meta.setdefault(key, None if key.startswith('parent_') else '')
    for key in list_fields:
        if key in value:
            if not isinstance(value[key], list):
                raise ScheduleValidationError(f'watch_meta.{key} 必须为列表')
            items = (str(item) if key == 'external_ids' and type(item) is int else item for item in value[key])
            meta[key] = list(dict.fromkeys(_required_text(item, f'watch_meta.{key}').strip() for item in items))
        else:
            meta.setdefault(key, [])
    for key, default in (('paused_by_user_at', None), ('paused_reason', None),
                         ('check_count', 0), ('last_check_at', None), ('last_check_excerpt', ''),
                         ('last_check_request_id', None)):
        meta.setdefault(key, default)
    return meta


def _apply_observe_metadata(meta, updates=None):
    defaults = watch_observer.OBSERVE_META_DEFAULTS
    updates = updates or {}
    for key, default in defaults.items():
        if key in updates:
            meta[key] = updates[key]
        else:
            meta.setdefault(key, default)
    states = meta['observe_running_states']
    meta['observe_running_states'] = list(dict.fromkeys(states))[-watch_observer.OBSERVE_MAX_RUNNING_STATES:]
    meta['observe_judge_calls'] = min(
        max(0, meta['observe_judge_calls']), watch_observer.OBSERVE_MAX_JUDGE_CALLS,
    )


def _is_observe(fields):
    return (fields['target_kind'] == 'script_check'
            and fields['target_config'].get('condition') == watch_observer.OBSERVE_CONDITION)


def _prepare_observe_metadata(fields, existing, content):
    meta = fields['watch_meta']
    config = fields['target_config']
    observe = _is_observe(fields)
    if not observe and not (existing and _is_observe(existing)):
        return
    old_config = existing['target_config'] if existing else {}
    changed = (config.get('condition'), config.get('script_type')) != (
        old_config.get('condition'), old_config.get('script_type'),
    )
    if not observe or changed or (
        existing and content is not None
        and content != read_managed_script(existing['job_id'], old_config['script_type'])
    ):
        for key in watch_observer.OBSERVE_META_DEFAULTS:
            meta.pop(key, None)
    if observe:
        _apply_observe_metadata(meta)


def _followup_config(job):
    config = job['target_config']
    return config['escalate_target']['target_config'] if job['target_kind'] in _WATCH_ESCALATING_KINDS else config


def _validate_payload(payload, *, is_update, existing, now):
    if not isinstance(payload, dict):
        raise ScheduleValidationError('任务数据必须为对象')
    extra_fields = payload.keys() - _JOB_FIELDS - _WATCH_FIELDS - {'delay_seconds', 'script_content', 'root_run_id'}
    if extra_fields:
        raise ScheduleValidationError(f'未知的任务字段 {next(iter(extra_fields))!r}')
    if is_update and existing is None:
        raise ScheduleValidationError('更新任务需要现有记录')
    existing = existing if is_update else None
    data = {field: existing[field] for field in _JOB_FIELDS if existing and field in existing}
    data.update({key: value for key, value in payload.items() if key in _JOB_FIELDS})
    data['name'] = _required_text(data.get('name'), 'name', maximum=120).strip()
    data.setdefault('enabled', True)
    if type(data['enabled']) is not bool:
        raise ScheduleValidationError('enabled 必须为布尔值')

    job_kind = data['job_kind'] = _choose(data.get('job_kind', 'schedule'), _JOB_KINDS, 'job_kind')
    if existing and job_kind != existing['job_kind']:
        raise ScheduleValidationError('job_kind 不得修改')
    is_watch = job_kind == 'async_watch'
    target_kind = data['target_kind'] = _choose(data.get('target_kind'), _TARGET_KINDS, 'target_kind')
    if is_watch:
        _choose(target_kind, ('script_check', 'session_followup', 'session_watch'), 'async_watch.target_kind')
        meta_input = payload.get('watch_meta', {})
        data['watch_meta'] = _watch_metadata(meta_input, (existing or {}).get('watch_meta'))
        periodic_requested = (data.get('interval_seconds') is not None
                              or isinstance(meta_input, dict) and 'backoff_intervals' in meta_input)
        watch_kind = 'interval' if target_kind in _WATCH_ESCALATING_KINDS or periodic_requested else 'once'
        data.setdefault('schedule_kind', watch_kind)
        allowed = ('once', 'interval') if target_kind == 'session_followup' else ('interval',)
        _choose(data['schedule_kind'], allowed, 'async_watch.schedule_kind')
        periodic = is_periodic_watch(data)
        if data['schedule_kind'] == 'interval' and data.get('interval_seconds') is None:
            data['interval_seconds'] = (DEFAULT_PERIODIC_WATCH_INTERVAL if periodic
                                        else 30 if target_kind == 'session_watch' else 120)
            if periodic and isinstance(meta_input, dict) and meta_input.get('backoff_intervals'):
                data['interval_seconds'] = meta_input['backoff_intervals'][0]
        if not existing or 'max_wakeups' in payload:
            default = DEFAULT_PERIODIC_WATCH_MAX_WAKEUPS if periodic else DEFAULT_WATCH_MAX_WAKEUPS
            data['max_wakeups'] = _integer(payload.get('max_wakeups', default),
                                           'max_wakeups', 1, MAX_PERIODIC_WATCH_WAKEUPS if periodic else 20)
        else:
            data['max_wakeups'] = existing['max_wakeups']
        ttl = _integer(payload.get('ttl_seconds', DEFAULT_WATCH_TTL_SECONDS),
                       'ttl_seconds', 60, _MAX_WATCH_TTL_SECONDS)
        chain_ttl = _integer(payload.get('chain_ttl_seconds', max(DEFAULT_CHAIN_TTL_SECONDS, ttl)),
                             'chain_ttl_seconds', 60, _MAX_WATCH_TTL_SECONDS)
        if not existing:
            data['chain_ttl_seconds'] = chain_ttl
        data['expires_at'] = now + ttl if not existing or 'ttl_seconds' in payload else existing['expires_at']
        dedupe = payload.get('dedupe_key', (existing or {}).get('dedupe_key'))
        data['dedupe_key'] = None if dedupe is None else _required_text(dedupe, 'dedupe_key', maximum=120).strip()
    elif target_kind == 'session_watch':
        raise ScheduleValidationError('session_watch 仅用于异步守望')
    elif payload.keys() & _WATCH_FIELDS:
        raise ScheduleValidationError('普通定时任务不接受异步守望字段')
    root_id = payload.get('root_run_id', (existing or {}).get('root_run_id'))
    if root_id is not None:
        data['root_run_id'] = _root_id(root_id)
    if existing and root_id != existing.get('root_run_id'):
        raise ScheduleValidationError('root_run_id 不得修改')

    kind = data['schedule_kind'] = _choose(data.get('schedule_kind'), _SCHEDULE_KINDS, 'schedule_kind')
    data['spawn_depth'] = _integer(data.get('spawn_depth', 0), 'spawn_depth', 0, 2**31 - 1)
    if existing and data['spawn_depth'] < existing.get('spawn_depth', 0):
        raise ScheduleValidationError('spawn_depth 不得降低')
    if not is_watch and data['spawn_depth'] >= 2:
        raise ScheduleValidationError('定时触发深度已达 2 层，不能再创建定时任务')
    if not is_watch and data['spawn_depth'] and kind != 'once':
        raise ScheduleValidationError('定时触发的会话只能创建一次性跟进任务')
    creator = data.setdefault('created_by_session_id', None)
    if creator is not None:
        _session_id(creator, 'created_by_session_id')
    if existing and creator != existing.get('created_by_session_id'):
        raise ScheduleValidationError('created_by_session_id 不得修改')

    config = data.get('target_config')
    config_patch = payload.get('target_config')
    if existing and target_kind == existing['target_kind'] and isinstance(config_patch, dict):
        config = {**existing['target_config'], **config_patch}
        if (config_patch.get('condition') == watch_observer.OBSERVE_CONDITION
                and 'pattern' not in config_patch):
            config.pop('pattern', None)
    config = dict(config) if isinstance(config, dict) else config
    inline = config.pop('script_content', None) if isinstance(config, dict) else None
    if 'script_content' in payload and inline is not None:
        raise ScheduleValidationError('script_content 只能填写一次')
    content = payload.get('script_content', inline)
    if content is not None:
        if target_kind != 'script_check':
            raise ScheduleValidationError('仅脚本巡检任务可托管脚本内容')
        data['script_content'] = content
    if isinstance(config, dict) and config.get('condition') == watch_observer.OBSERVE_CONDITION and not is_watch:
        raise ScheduleValidationError('observe 条件仅用于异步守望')
    data['target_config'] = _target_config(target_kind, config)
    if content is not None:
        _validate_script(content, data['target_config']['script_type'], is_watch=is_watch)
    if is_watch:
        if data['target_config'].get('condition') == watch_observer.OBSERVE_CONDITION and target_kind != 'script_check':
            raise ScheduleValidationError('observe 条件仅用于脚本观测守望')
        _prepare_observe_metadata(data, existing, content)
        if target_kind in _WATCH_ESCALATING_KINDS and (data['target_config'].get('escalate_target') or {}).get(
                'target_kind') != 'session_followup':
            raise ScheduleValidationError('条件守望必须配置 session_followup 联动目标')
        sid = _followup_config(data)['session_id']
        if target_kind == 'session_watch' and data['target_config']['watch_session_id'] == sid:
            raise ScheduleValidationError('会话守望的目标会话不能与原会话相同')
        if creator is not None and sid != creator:
            raise ScheduleValidationError('异步守望只能唤醒原会话')
        data['created_by_session_id'] = sid
    _validate_timing(data, payload, existing, now)

    high_frequency = kind == 'interval' and data['interval_seconds'] < 3600
    timing_changed = existing is None or kind != existing['schedule_kind']
    target_changed = existing is None or target_kind != existing['target_kind']
    if timing_changed and 'misfire_policy' not in payload:
        data['misfire_policy'] = 'run_once' if kind == 'once' else 'skip' if high_frequency else 'run_latest'
    if timing_changed and 'misfire_grace_seconds' not in payload:
        data['misfire_grace_seconds'] = 300 if high_frequency else 86400
    if target_changed and 'overlap_policy' not in payload:
        data['overlap_policy'] = 'queue' if target_kind == 'session_followup' else 'skip'
    if (target_changed or timing_changed) and 'notify_policy' not in payload:
        data['notify_policy'] = 'on_trigger' if kind != 'once' and target_kind in _WATCH_ESCALATING_KINDS else 'always'
    _choose(data.get('misfire_policy'), ('run_once', 'run_latest', 'skip'), 'misfire_policy')
    _choose(data.get('overlap_policy'), ('queue', 'skip', 'cancel_prev'), 'overlap_policy')
    if data['overlap_policy'] == 'cancel_prev' and target_kind != 'script_check':
        raise ScheduleValidationError('cancel_prev 仅适用于脚本巡检任务')
    _choose(data.get('notify_policy'), ('always', 'on_trigger', 'on_error', 'never'), 'notify_policy')
    _integer(data.get('misfire_grace_seconds'), 'misfire_grace_seconds', 0, 2**31 - 1)
    data['max_consecutive_failures'] = _integer(
        data.get('max_consecutive_failures', 3), 'max_consecutive_failures', 1, 2**31 - 1,
    )
    return data


def validate_job_payload(payload, *, is_update=False, existing=None):
    """Return normalized task fields or raise an HTTP-compatible validation error."""
    return _validate_payload(payload, is_update=is_update, existing=existing, now=time.time())


@contextmanager
def _open_directory(path, *, parent=None, create=False):
    if create:
        try:
            os.mkdir(path, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ScheduleValidationError('托管脚本目录必须是真实目录') from exc
        raise
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _scripts_root(*, create=False):
    root = Path(paths.DATA_DIR)
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _open_directory(root) as data_fd:
        with _open_directory('schedules', parent=data_fd, create=create) as schedules_fd:
            with _open_directory('scripts', parent=schedules_fd, create=create) as scripts_fd:
                yield scripts_fd


def _check_job_id(job_id):
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise ScheduleValidationError('无效的 job_id')
    return job_id


def write_managed_script(job_id, script_type, content):
    """Atomically replace a Tower-owned UTF-8 script and return its Path."""
    _check_job_id(job_id)
    name = 'check.' + _script_type(script_type)
    data = _script_bytes(content)
    with _scripts_root(create=True) as root_fd, _open_directory(job_id, parent=root_fd, create=True) as job_fd:
        temp_name = '.check-' + secrets.token_hex(8)
        fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700, dir_fd=job_fd)
        try:
            with os.fdopen(fd, 'wb') as file:
                os.fchmod(file.fileno(), 0o700)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_name, name, src_dir_fd=job_fd, dst_dir_fd=job_fd)
        finally:
            try:
                os.unlink(temp_name, dir_fd=job_fd)
            except FileNotFoundError:
                pass
    return Path(paths.DATA_DIR) / 'schedules' / 'scripts' / job_id / name


def read_managed_script(job_id, script_type):
    """Read a managed script as text, or return None if absent."""
    _check_job_id(job_id)
    name = 'check.' + _script_type(script_type)
    try:
        with _scripts_root() as root_fd, _open_directory(job_id, parent=root_fd) as job_fd:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=job_fd)
            with os.fdopen(fd, 'rb') as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise ScheduleValidationError('托管脚本必须是普通文件')
                data = file.read(_MAX_SCRIPT_SIZE + 1)
                if len(data) > _MAX_SCRIPT_SIZE:
                    raise ScheduleValidationError('脚本大小不得超过 128 KB')
                return data.decode('utf-8')
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ScheduleValidationError('托管脚本不得为符号链接') from exc
        raise


def delete_managed_scripts(job_id):
    """Remove a job's managed scripts without following symlinks."""
    _check_job_id(job_id)
    try:
        with _scripts_root() as root_fd:
            with _open_directory(job_id, parent=root_fd) as job_fd:
                names = os.listdir(job_fd)
                for name in names:
                    mode = os.stat(name, dir_fd=job_fd, follow_symlinks=False).st_mode
                    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                        raise ScheduleValidationError('托管脚本目录含有非脚本文件')
                for name in names:
                    os.unlink(name, dir_fd=job_fd)
            os.rmdir(job_id, dir_fd=root_fd)
    except FileNotFoundError:
        pass


@contextmanager
def _connection(*, write=False, data_dir=None, query_only=False, immutable=False):
    directory = Path(paths.DATA_DIR if data_dir is None else data_dir)
    database = directory / 'schedules.sqlite3'
    if not write and not database.exists():
        # An empty store is a valid read result, not an initialization request.
        yield None
        return

    def open_reader():
        if not stat.S_ISREG(database.lstat().st_mode):
            raise ScheduleValidationError('调度数据库必须是普通文件')
        mode = '?mode=ro&immutable=1' if immutable else '?mode=ro'
        conn = sqlite3.connect(database.absolute().as_uri() + mode, uri=True, timeout=5,
                               isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            return conn
        except BaseException:
            conn.close()
            raise

    if query_only:
        # The immutable snapshot ignores WAL and must never enter the regular reader pool.
        reader = open_reader() if immutable else acquire_connection(
            database, readonly=True, mode_tag='schedule_store', open_fn=open_reader,
        )
        with closing(reader) as conn:
            yield conn
        return

    def open_connection():
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if not stat.S_ISREG(database.lstat().st_mode):
                raise ScheduleValidationError('调度数据库必须是普通文件')
        else:
            os.close(fd)
        conn = sqlite3.connect(database, timeout=5, isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA busy_timeout=5000')
            conn.execute('PRAGMA foreign_keys=ON')
            with _DB_INIT_LOCK:
                if not is_schema_initialized('schedule_store', database, conn=conn):
                    if conn.execute('PRAGMA user_version').fetchone()[0] < 5:
                        conn.execute('PRAGMA journal_mode=WAL')
                        _migrate(conn)
                    mark_schema_initialized('schedule_store', database, conn=conn)
            conn.execute('PRAGMA synchronous=NORMAL')
            ensure_wal_keeper(database)
            return conn
        except BaseException:
            conn.close()
            raise

    with closing(acquire_connection(database, mode_tag='schedule_store', open_fn=open_connection)) as conn:
        if write:
            conn.execute('BEGIN IMMEDIATE')
        with conn:
            yield conn


def _migrate(conn):
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if version >= 5:
        return
    table_row = conn.execute("SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'schedule_jobs'").fetchone()
    needs_rebuild = table_row is not None and any(
        marker not in (table_row['sql'] or '') for marker in ("'callback_pending'", "'session_watch'"))
    if needs_rebuild:
        conn.execute('PRAGMA foreign_keys=OFF')
    try:
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version >= 5:
                return
            if version == 0:
                for statement in _SCHEMA.strip().rstrip(';').split(';'):
                    conn.execute(statement)
            if version < 2:
                columns = {row['name'] for row in conn.execute('PRAGMA table_info(schedule_jobs)')}
                for name, definition in _WATCH_COLUMNS.items():
                    if name not in columns:
                        conn.execute(f'ALTER TABLE schedule_jobs ADD COLUMN {name} {definition}')
                if not any(row['name'] == 'watch_trigger' for row in conn.execute('PRAGMA table_info(schedule_runs)')):
                    conn.execute('ALTER TABLE schedule_runs ADD COLUMN watch_trigger TEXT')
                for statement in _WATCH_SCHEMA.strip().rstrip(';').split(';'):
                    conn.execute(statement)
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(schedule_watch_chains)')}
            for name, definition in _WATCH_CHAIN_COLUMNS.items():
                if name not in columns:
                    conn.execute(f'ALTER TABLE schedule_watch_chains ADD COLUMN {name} {definition}')
            if needs_rebuild:
                existing_cols = [row['name'] for row in conn.execute('PRAGMA table_info(schedule_jobs)')]
                col_list = ', '.join(existing_cols)
                conn.execute(f'CREATE TABLE schedule_jobs_v4 ({_SCHEDULE_JOBS_COLUMNS})')
                conn.execute(f'INSERT INTO schedule_jobs_v4 ({col_list}) SELECT {col_list} FROM schedule_jobs')
                conn.execute('DROP TABLE schedule_jobs')
                conn.execute('ALTER TABLE schedule_jobs_v4 RENAME TO schedule_jobs')
                for statement in _SCHEDULE_JOBS_INDEXES.strip().rstrip(';').split(';'):
                    conn.execute(statement)
            for statement in _CALLBACK_SCHEMA.strip().rstrip(';').split(';'):
                conn.execute(statement)
            conn.execute('PRAGMA user_version=5')
    finally:
        if needs_rebuild:
            conn.execute('PRAGMA foreign_keys=ON')


def _now(now):
    return time.time() if now is None else now


def _job(row):
    if row is None:
        return None
    job = dict(row)
    job['enabled'] = bool(job['enabled'])
    quiet = job.pop('quiet_hours_json')
    job['quiet_hours'] = json.loads(quiet) if quiet is not None else None
    job['target_config'] = json.loads(job.pop('target_config_json'))
    meta = job.pop('watch_meta_json')
    job['watch_meta'] = json.loads(meta) if meta is not None else None
    return job


def _run(row):
    if row is None:
        return None
    run = dict(row)
    run['triggered_condition'] = bool(run['triggered_condition'])
    return run


def _stored_job_fields(job):
    fields = dict(job)
    fields.pop('pending_callback', None)
    quiet = fields.pop('quiet_hours')
    fields['quiet_hours_json'] = json.dumps(quiet) if quiet is not None else None
    fields['target_config_json'] = json.dumps(fields.pop('target_config'), ensure_ascii=False)
    if 'watch_meta' in fields:
        fields['watch_meta_json'] = json.dumps(fields.pop('watch_meta'), ensure_ascii=False)
    return fields


def _insert(conn, table, fields):
    columns = ', '.join(fields)
    placeholders = ', '.join('?' for _ in fields)
    conn.execute(f'INSERT INTO {table} ({columns}) VALUES ({placeholders})', tuple(fields.values()))


def _update(conn, table, key, value, fields):
    if fields:
        assignments = ', '.join(f'{field} = ?' for field in fields)
        conn.execute(f'UPDATE {table} SET {assignments} WHERE {key} = ?', (*fields.values(), value))


# Public reads use the live chain budget; mutation reads retain only persisted job columns.
_JOB_WITH_CHAIN_SQL = """
    SELECT j.*, c.expires_at AS chain_expires_at, c.wakeup_count AS chain_wakeups,
           c.stalled_wakeups, c.max_wakeups AS chain_max_wakeups
    FROM schedule_jobs j
    LEFT JOIN schedule_watch_chains c
      ON j.job_kind = 'async_watch' AND c.root_run_id = j.root_run_id
"""


def _job_with_chain(row):
    job = _job(row)
    if job is None:
        return None
    chain_max = job.pop('chain_max_wakeups')
    if chain_max is None:
        # Ordinary schedules and legacy watches without a chain keep their original shape.
        for field in ('chain_expires_at', 'chain_wakeups', 'stalled_wakeups'):
            job.pop(field)
    else:
        job['max_wakeups'] = chain_max
        job['remaining_wakeups'] = max(0, chain_max - job['chain_wakeups'])
    return job


def _find_job(conn, job_id, *, required=True):
    job = _job(conn.execute('SELECT * FROM schedule_jobs WHERE job_id = ?', (job_id,)).fetchone())
    if job is None and required:
        raise ScheduleValidationError('定时任务不存在', status=404)
    return job


def _find_run(conn, run_id, *, required=True):
    run = _run(conn.execute('SELECT * FROM schedule_runs WHERE run_id = ?', (run_id,)).fetchone())
    if run is None and required:
        raise ScheduleValidationError('运行记录不存在', status=404)
    return run


def _initial_slot(job, now):
    boundary = -math.inf if job['schedule_kind'] == 'once' else now
    return _cap_slot(schedule_cron.compute_next_run(job, after_ts=boundary), job.get('expires_at'))


def _cap_slot(slot, expires_at):
    if expires_at is None:
        return slot
    return expires_at if slot is None else min(slot, expires_at)


def _chain(conn, root_run_id):
    row = conn.execute('SELECT * FROM schedule_watch_chains WHERE root_run_id = ?', (root_run_id,)).fetchone()
    if row is None:
        return {}
    state = dict(row)
    state['chain_wakeups'] = state['wakeup_count']
    state['remaining_wakeups'] = state['max_wakeups'] - state['wakeup_count']
    return state


def watch_chain_state(root_run_id):
    root_run_id = _root_id(root_run_id)
    with _connection() as conn:
        if conn is None:
            return {}
        return _chain(conn, _root_id(root_run_id))


def _check_chain(chain, now):
    if now >= chain['expires_at']:
        raise ScheduleValidationError('异步守望因果链已达截止时间', status=409)
    if chain['remaining_wakeups'] <= 0:
        raise ScheduleValidationError('异步守望因果链的唤醒预算已耗尽', status=409)


def _check_watch_capacity(conn, fields, job_id):
    if not fields['enabled']:
        return
    count = conn.execute("""
        SELECT COUNT(*) FROM schedule_jobs
        WHERE created_by_session_id = ? AND job_kind = 'async_watch' AND status = 'active' AND job_id != ?
    """, (fields['created_by_session_id'], job_id)).fetchone()[0]
    if count >= 3:
        raise ScheduleValidationError('同一会话最多同时启用 3 个异步守望', status=409)


def _watch_stage_signature(meta):
    stage = meta.get('stage') or ''
    external_ids = sorted(set(meta.get('external_ids') or ()))
    return json.dumps([stage, external_ids], ensure_ascii=False) if stage or external_ids else None


def _park_stalled_watch(conn, fields, now):
    parent = _job(conn.execute("""
        SELECT j.* FROM schedule_jobs j
        WHERE j.root_run_id = ? AND j.created_by_session_id = ?
          AND j.job_kind = 'async_watch' AND (
              j.status IN ('active', 'completed')
              OR (j.status = 'paused' AND json_extract(j.watch_meta_json, '$.paused_by') = 'limit_stalled')
          )
          AND NOT EXISTS (
              SELECT 1 FROM schedule_jobs replacement
              WHERE replacement.created_by_session_id = j.created_by_session_id
                AND replacement.dedupe_key = j.dedupe_key AND replacement.job_id != j.job_id
                AND replacement.status IN ('active', 'paused', 'paused_error', 'callback_pending')
          )
        ORDER BY (j.job_id = ?) DESC, j.created_at DESC, j.rowid DESC LIMIT 1
    """, (fields['root_run_id'], fields['created_by_session_id'],
          fields['watch_meta'].get('parent_job_id') or '')).fetchone())
    if parent is not None and parent['status'] != 'paused':
        _update(conn, 'schedule_jobs', 'job_id', parent['job_id'],
                dict(_watch_limit_fields(parent, 'limit_stalled'), updated_at=now))


def _prepare_watch(conn, fields, job_id, now, *, new=False):
    root_id = fields.setdefault('root_run_id', 'watch_' + job_id)
    chain_ttl = fields.pop('chain_ttl_seconds', None)
    chain = _chain(conn, root_id)
    if chain:
        _check_chain(chain, now)
        fields['expires_at'] = min(fields['expires_at'], chain['expires_at'])
        fields['max_wakeups'] = chain['max_wakeups']
    else:
        chain_expires_at = now + chain_ttl
        fields['expires_at'] = min(fields['expires_at'], chain_expires_at)
        _insert(conn, 'schedule_watch_chains', {
            'root_run_id': root_id, 'expires_at': chain_expires_at,
            'max_wakeups': fields['max_wakeups'],
            'last_stage_sig': _watch_stage_signature(fields['watch_meta']),
        })
    if now >= fields['expires_at']:
        raise ScheduleValidationError('异步守望已达截止时间', status=409)
    if chain and new:
        signature = _watch_stage_signature(fields['watch_meta'])
        advanced = bool(signature and signature != chain['last_stage_sig'])
        stalled = 0 if advanced else chain['stalled_wakeups'] + 1
        changes = {'stalled_wakeups': stalled}
        if advanced:
            changes['last_stage_sig'] = signature
        _update(conn, 'schedule_watch_chains', 'root_run_id', root_id, changes)
        threshold = 2 if fields['target_kind'] in _WATCH_ESCALATING_KINDS else 3
        if stalled >= threshold:
            _park_stalled_watch(conn, fields, now)
            return f'异步守望已连续原地续等 {stalled} 次，已达熔断阈值，请等待用户手动续期'
    _check_watch_capacity(conn, fields, job_id)
    return None


def _apply_watch_controller(meta, role_id, escalated):
    if isinstance(role_id, str) and role_id.strip():
        meta.update(team_controller_role_id=role_id.strip(), team_escalated_to_coordinator=escalated is True)


def create_job(payload, *, now=None, parent_job_id=None, parent_run_id=None, preflight_excerpt='', preflight_meta=None,
               team_controller_role_id=None, team_escalated_to_coordinator=None):
    now = _now(now)
    fields = _validate_payload(payload, is_update=False, existing=None, now=now)
    content = fields.pop('script_content', None)
    job_id = 'sched_' + secrets.token_hex(6)
    fields.update(job_id=job_id, created_at=now, updated_at=now)
    fields['status'] = 'active' if fields['enabled'] else 'paused'
    if parent_job_id or parent_run_id:
        fields.setdefault('watch_meta', {}).update(parent_job_id=parent_job_id, parent_run_id=parent_run_id)
    script_written = False
    try:
        with _connection(write=True) as conn:
            if fields['job_kind'] == 'async_watch':
                fields['watch_meta']['handoff_at'] = now
                existing = _job(conn.execute("""
                    SELECT * FROM schedule_jobs WHERE job_kind = 'async_watch'
                      AND created_by_session_id = ? AND dedupe_key = ?
                      AND status IN ('active', 'paused', 'paused_error', 'callback_pending')
                """, (fields['created_by_session_id'], fields['dedupe_key'])).fetchone())
                if existing:
                    if existing['status'] == 'callback_pending':
                        _attach_callbacks(conn, [existing])
                        return existing
                    if is_watch_parked(existing):
                        raise ScheduleValidationError(existing['watch_meta']['paused_reason'], status=409)
                    if fields.get('root_run_id') not in (None, existing['root_run_id']):
                        incoming = _chain(conn, fields['root_run_id'])
                        if incoming:
                            _check_chain(incoming, now)
                    fields.update(
                        root_run_id=existing['root_run_id'], created_at=existing['created_at'],
                        expires_at=min(fields['expires_at'], existing['expires_at']),
                        enabled=existing['enabled'], status=existing['status'],
                        spawn_depth=max(fields['spawn_depth'], existing['spawn_depth']),
                    )
                    meta = dict(payload.get('watch_meta', {}), handoff_at=now)
                    if parent_job_id or parent_run_id:
                        meta.update(parent_job_id=parent_job_id, parent_run_id=parent_run_id)
                    fields['watch_meta'] = _watch_metadata(meta, existing['watch_meta'])
                    _apply_watch_controller(fields['watch_meta'], team_controller_role_id,
                                            team_escalated_to_coordinator)
                    _prepare_observe_metadata(fields, existing, content)
                    if _is_observe(fields):
                        _apply_observe_metadata(fields['watch_meta'], preflight_meta)
                    if preflight_excerpt:
                        fields['watch_meta']['last_check_excerpt'] = preflight_excerpt[:2400]
                    existing_id = existing['job_id']
                    fields.pop('job_id')
                    _prepare_watch(conn, fields, existing_id, now)
                    slot = _initial_slot(fields, now)
                    same_timing = all(fields[key] == existing[key] for key in
                                      ('schedule_kind', 'run_at', 'interval_seconds', 'quiet_hours', 'timezone'))
                    if same_timing and existing['next_run_at'] is not None:
                        slot = _cap_slot(existing['next_run_at'], fields['expires_at'])
                    fields['next_run_at'] = slot if fields['enabled'] else existing['next_run_at']
                    _update(conn, 'schedule_jobs', 'job_id', existing_id, _stored_job_fields(fields))
                    if content is not None:
                        write_managed_script(existing_id, fields['target_config']['script_type'], content)
                    return _find_job(conn, existing_id)
                _apply_watch_controller(fields['watch_meta'], team_controller_role_id, team_escalated_to_coordinator)
                if preflight_excerpt:
                    fields['watch_meta']['last_check_excerpt'] = preflight_excerpt[:2400]
                if _is_observe(fields):
                    _apply_observe_metadata(fields['watch_meta'], preflight_meta)
                parked_reason = _prepare_watch(conn, fields, job_id, now, new=True)
            else:
                parked_reason = None
            if parked_reason is None:
                fields['next_run_at'] = _initial_slot(fields, now)
                _insert(conn, 'schedule_jobs', _stored_job_fields(fields))
                if content is not None:
                    write_managed_script(job_id, fields['target_config']['script_type'], content)
                    script_written = True
                return _find_job(conn, job_id)
        # Commit the circuit breaker before returning a conflict for the rejected registration.
        raise WatchStalledError(parked_reason)
    except Exception:
        if script_written:
            delete_managed_scripts(job_id)
        raise


def get_job(job_id, *, include_script=False):
    _check_job_id(job_id)
    with _connection() as conn:
        if conn is None:
            return None
        job = _job_with_chain(conn.execute(
            _JOB_WITH_CHAIN_SQL + ' WHERE j.job_id = ?', (job_id,),
        ).fetchone())
        _attach_callbacks(conn, [job] if job else [])
        if include_script and job and job['target_kind'] == 'script_check':
            job['script_content'] = read_managed_script(job_id, job['target_config']['script_type'])
        return job


def list_jobs(*, session_id=None, status=None, job_kind=None, root_run_id=None):
    sql = _JOB_WITH_CHAIN_SQL + ' WHERE 1'
    args = []
    if session_id is not None:
        _session_id(session_id, 'session_id')
        sql += " AND (j.created_by_session_id = ? OR j.target_kind = 'session_followup')"
        args.append(session_id)
    if status is not None:
        sql += ' AND j.status = ?'
        args.append(_choose(status, _JOB_STATUSES, 'status'))
    if job_kind is not None:
        sql += ' AND j.job_kind = ?'
        args.append(_choose(job_kind, _JOB_KINDS, 'job_kind'))
    if root_run_id is not None:
        sql += ' AND j.root_run_id = ?'
        args.append(_root_id(root_run_id))
    with _connection() as conn:
        if conn is None:
            return []
        jobs = [_job_with_chain(row) for row in conn.execute(sql + ' ORDER BY j.created_at DESC, j.job_id', args)]
        _attach_callbacks(conn, jobs)
    if session_id is None:
        return jobs
    return [job for job in jobs if job['created_by_session_id'] == session_id or (
        job['target_kind'] == 'session_followup' and job['target_config']['session_id'] == session_id
    )]


def update_job(job_id, payload, *, now=None, preflight_excerpt='', preflight_meta=None, expected_updated_at=None):
    _check_job_id(job_id)
    now = _now(now)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id)
        if expected_updated_at is not None and job['updated_at'] != expected_updated_at:
            raise ScheduleValidationError('预检期间定时任务已变更，请重试', status=409)
        fields = _validate_payload(payload, is_update=True, existing=job, now=now)
        content = fields.pop('script_content', None)
        is_watch = job['job_kind'] == 'async_watch'
        if is_watch:
            if job['status'] == 'completed':
                raise ScheduleValidationError('异步守望已结束', status=409)
            if fields['watch_meta'].get('handoff_at') != (job['watch_meta'] or {}).get('handoff_at'):
                raise ScheduleValidationError('watch_meta.handoff_at 仅在守望登记或交棒时更新')
            if fields['enabled'] and job['status'] != 'active':
                raise ScheduleValidationError('请通过 resume 恢复异步守望', status=409)
            if fields['dedupe_key'] != job['dedupe_key']:
                raise ScheduleValidationError('dedupe_key 不得修改')
            fields['expires_at'] = min(fields['expires_at'], job['expires_at'])
            if fields['enabled']:
                _prepare_watch(conn, fields, job_id, now)
            else:
                fields['max_wakeups'] = job['max_wakeups']
            if preflight_excerpt:
                fields['watch_meta']['last_check_excerpt'] = preflight_excerpt[:2400]
            if _is_observe(fields):
                _apply_observe_metadata(fields['watch_meta'], preflight_meta)
        timing = ('schedule_kind', 'run_at', 'cron_expr', 'interval_seconds', 'timezone', 'quiet_hours')
        rescheduled = any(fields[field] != job[field] for field in timing)
        rearmed_once = fields['schedule_kind'] != 'once' or fields['run_at'] != job['run_at']
        if rescheduled and (job['next_run_at'] is not None or rearmed_once):
            fields['next_run_at'] = _initial_slot(dict(fields, created_at=job['created_at']), now)

        if fields['enabled'] != job['enabled']:
            fields['status'] = 'active' if fields['enabled'] else 'paused'
            if fields['enabled']:
                if job['status'] == 'completed' and not rearmed_once:
                    raise ScheduleValidationError('已完成的一次性任务需要设置新的触发时间')
                fields.update(consecutive_failures=0, last_error=None)
                if fields['schedule_kind'] != 'once':
                    fields['next_run_at'] = _initial_slot(dict(fields, created_at=job['created_at']), now)
        elif job['status'] == 'completed' and rescheduled and rearmed_once:
            fields['status'] = 'paused'
        if is_watch and fields.get('next_run_at', job['next_run_at']) is not None:
            fields['next_run_at'] = _cap_slot(fields.get('next_run_at', job['next_run_at']), fields['expires_at'])

        if job['job_kind'] == 'async_watch' and job['status'] == 'callback_pending':
            raise ScheduleValidationError('回调待处理，请先重投、转交或暂停', status=409)
        fields['updated_at'] = now
        _update(conn, 'schedule_jobs', 'job_id', job_id, _stored_job_fields(fields))
        if content is not None:
            write_managed_script(job_id, fields['target_config']['script_type'], content)
        return _find_job(conn, job_id)


def pause_job(job_id, *, reason=None, is_error=False):
    _check_job_id(job_id)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id)
        now = time.time()
        if job['job_kind'] == 'async_watch':
            _pause_watch(conn, job, now, reason=reason, paused_by='user_pause', is_error=is_error,
                         last_error=reason)
        elif job['status'] != 'completed':
            changes = {'enabled': False, 'status': 'paused_error' if is_error else 'paused', 'updated_at': now}
            if reason is not None:
                changes['last_error'] = reason
            _update(conn, 'schedule_jobs', 'job_id', job_id, changes)
        return _find_job(conn, job_id)


def resume_job(job_id, *, now=None):
    _check_job_id(job_id)
    now = _now(now)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id)
        if job['status'] == 'callback_pending':
            raise ScheduleValidationError('回调待处理，请使用重投或转交', status=409)
        if job['status'] == 'completed':
            raise ScheduleValidationError('已完成的一次性任务需要设置新的触发时间')
        changes = {}
        if job['job_kind'] == 'async_watch':
            if is_watch_parked(job):
                raise ScheduleValidationError('异步守望已停靠，请通过续期恢复', status=409)
            _prepare_watch(conn, dict(job, enabled=True), job_id, now)
            meta = dict(job['watch_meta'], paused_by_user_at=None, paused_reason=None)
            meta.pop('paused_by', None)
            if _is_observe(job):
                _apply_observe_metadata(meta, {
                    'observe_judge_calls': 0, 'observe_last_verdict': None, 'observe_last_reason': '',
                })
            for key in ('stagnant_judge_calls', 'stagnant_last_verdict', 'stagnant_last_reason',
                        'stagnant_verified_hashes'):
                meta.pop(key, None)
            changes['watch_meta_json'] = json.dumps(meta, ensure_ascii=False)
        slot = _initial_slot(job, now)
        if job['schedule_kind'] == 'once' and job['next_run_at'] is None:
            # A claimed one-shot keeps its ledger slot even when paused while running.
            running = conn.execute(
                "SELECT 1 FROM schedule_runs WHERE job_id = ? AND trigger_source != 'manual' AND status = 'running'",
                (job_id,),
            ).fetchone()
            if running is not None:
                slot = None
            else:
                prior = conn.execute(
                    'SELECT 1 FROM schedule_runs WHERE idempotency_key = ?', (_scheduled_key(job_id, slot),),
                ).fetchone()
                if prior is not None and job['job_kind'] == 'async_watch':
                    slot = job['expires_at']
                elif prior is not None:
                    raise ScheduleValidationError('一次性任务已触发，需要设置新的触发时间')
        changes.update({
            'status': 'active', 'enabled': True, 'next_run_at': slot, 'consecutive_failures': 0,
            'last_error': None, 'updated_at': now,
        })
        _update(conn, 'schedule_jobs', 'job_id', job_id, changes)
        return _find_job(conn, job_id)


def extend_watch(job_id, *, extend_seconds=DEFAULT_EXTEND_SECONDS, extend_wakeups=6, now=None):
    _check_job_id(job_id)
    _integer(extend_seconds, 'extend_seconds', 300, _MAX_WATCH_TTL_SECONDS)
    _integer(extend_wakeups, 'extend_wakeups', 0, 20)
    now = _now(now)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id)
        if job['job_kind'] != 'async_watch':
            raise ScheduleValidationError('仅异步守望可以续期')
        if job['status'] == 'callback_pending':
            raise ScheduleValidationError('回调待处理，请先重投或转交', status=409)
        if job['status'] == 'completed':
            raise ScheduleValidationError('异步守望已结束，无法续期', status=409)
        chain = _chain(conn, job['root_run_id'])
        chain_expires_at = min(now + _MAX_WATCH_TTL_SECONDS, max(now, chain['expires_at']) + extend_seconds)
        max_wakeups = chain['max_wakeups'] + extend_wakeups
        expires_at = min(max(now, job['expires_at']) + extend_seconds, chain_expires_at)
        changes = {'expires_at': expires_at, 'max_wakeups': max_wakeups, 'updated_at': now}
        if job['status'] in ('paused', 'paused_error'):
            _check_watch_capacity(conn, dict(job, enabled=True), job_id)
            meta = dict(job['watch_meta'], paused_by_user_at=None, paused_reason=None, observe_judge_calls=0)
            meta.pop('paused_by', None)
            if _is_observe(job):
                _apply_observe_metadata(meta, {'observe_last_verdict': None, 'observe_last_reason': ''})
            for key in ('stagnant_judge_calls', 'stagnant_last_verdict', 'stagnant_last_reason',
                        'stagnant_verified_hashes'):
                meta.pop(key, None)
            changes.update(enabled=True, status='active', last_error=None, consecutive_failures=0,
                           watch_meta_json=json.dumps(meta, ensure_ascii=False))
            if job['schedule_kind'] == 'once':
                changes['run_at'] = min(now + min(1800, extend_seconds), expires_at)
            changes['next_run_at'] = _initial_slot(dict(job, **changes), now)
        else:
            slot = job['next_run_at']
            if slot is None or slot == job['expires_at']:
                if job['schedule_kind'] == 'interval':
                    slot = _initial_slot(dict(job, **changes), now)
                elif job['run_at'] > now:
                    slot = job['run_at']
                else:
                    slot = expires_at
            changes['next_run_at'] = _cap_slot(slot, expires_at)
        _update(conn, 'schedule_watch_chains', 'root_run_id', job['root_run_id'], {
            'expires_at': chain_expires_at, 'max_wakeups': max_wakeups, 'stalled_wakeups': 0,
        })
        _update(conn, 'schedule_jobs', 'job_id', job_id, changes)
        return dict(_find_job(conn, job_id), chain_expires_at=chain_expires_at, stalled_wakeups=0,
                    chain_wakeups=chain['wakeup_count'], remaining_wakeups=max_wakeups - chain['wakeup_count'])


def delete_job(job_id):
    _check_job_id(job_id)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id, required=False)
        if job and job['job_kind'] == 'async_watch':
            _cancel_pending_watch_wakeups(conn, job, time.time(), '异步守望已注销')
        cursor = conn.execute('DELETE FROM schedule_jobs WHERE job_id = ?', (job_id,))
        delete_managed_scripts(job_id)
        return cursor.rowcount > 0


def summary_counts():
    with _connection() as conn:
        if conn is None:
            return dict(active=0, paused=0, paused_error=0, callback_pending=0, running=0, watching=0)
        row = conn.execute("""
            SELECT
                (SELECT COUNT(*) FROM schedule_jobs WHERE status = 'active') AS active,
                (SELECT COUNT(*) FROM schedule_jobs WHERE status = 'paused') AS paused,
                (SELECT COUNT(*) FROM schedule_jobs WHERE status = 'paused_error') AS paused_error,
                (SELECT COUNT(*) FROM schedule_jobs WHERE status = 'callback_pending') AS callback_pending,
                (SELECT COUNT(*) FROM schedule_runs WHERE status = 'running') AS running,
                (SELECT COUNT(*) FROM schedule_jobs WHERE status = 'active' AND job_kind = 'async_watch') AS watching
        """).fetchone()
        return dict(row)


def _watch_rows(conn, session_id, include_paused, *, for_pause=False):
    args = ()
    sql = """
        SELECT j.*, c.wakeup_count AS chain_wakeups, c.expires_at AS chain_expires_at,
               c.stalled_wakeups, c.max_wakeups AS chain_max_wakeups FROM schedule_jobs j
        JOIN schedule_watch_chains c ON c.root_run_id = j.root_run_id
        WHERE j.job_kind = 'async_watch'
    """
    if for_pause:
        sql += f"""
            AND (j.status IN ('active', 'callback_pending') OR EXISTS (
                SELECT 1 FROM schedule_runs WHERE job_id = j.job_id AND {_PENDING_WATCH_WAKEUP}
            ))
        """
    elif include_paused:
        sql += " AND j.status IN ('active', 'paused', 'paused_error', 'callback_pending')"
    else:
        sql += " AND j.status = 'active'"
    if session_id is not None:
        sql += ' AND j.created_by_session_id = ?'
        args = (_session_id(session_id, 'session_id'),)
    jobs = [_job(row) for row in conn.execute(sql + ' ORDER BY j.created_at DESC, j.job_id', args)]
    for job in jobs:
        job['max_wakeups'] = job.pop('chain_max_wakeups')
        if _is_observe(job):
            job['mode'] = watch_observer.OBSERVE_CONDITION
        else:
            job['mode'] = 'predicate' if job['target_kind'] == 'script_check' else 'relay'
    _attach_callbacks(conn, jobs)
    return jobs


def list_active_watches(session_id=None, *, include_paused=False):
    if session_id is not None:
        _session_id(session_id, 'session_id')
    with _connection() as conn:
        if conn is None:
            return []
        return _watch_rows(conn, session_id, include_paused)


def list_watches_by_session(*, include_paused=True):
    grouped = {}
    for job in list_active_watches(include_paused=include_paused):
        grouped.setdefault(job['created_by_session_id'], []).append(job)
    return grouped


def _watch_armed_at(job) -> float:
    return float(max(job['created_at'], (job.get('watch_meta') or {}).get('handoff_at') or 0))


def has_active_watch(session_id, *, created_after=None, armed_after=None, job_id=None):
    return [
        job for job in list_active_watches(session_id)
        if (created_after is None or job['created_at'] >= created_after)
        and (armed_after is None or _watch_armed_at(job) >= armed_after)
        and (job_id is None or job['job_id'] == job_id)
    ]


def has_pending_watch_callback(session_id, *, armed_after=None) -> bool:
    try:
        sid = _session_id(session_id, 'session_id')
        with _connection(query_only=True) as conn:
            if conn is None:
                return False
            rows = conn.execute("""
                SELECT j.created_at, j.watch_meta_json FROM schedule_jobs j
                JOIN schedule_callback_outbox o ON o.job_id = j.job_id
                WHERE j.job_kind = 'async_watch' AND j.created_by_session_id = ?
                  AND j.status = 'callback_pending' AND o.status IN ('pending', 'delivering')
            """, (sid,))
            return any(armed_after is None or _watch_armed_at({
                'created_at': row['created_at'],
                'watch_meta': json.loads(row['watch_meta_json']) if row['watch_meta_json'] else None,
            }) >= armed_after for row in rows)
    except (OSError, sqlite3.Error, ScheduleValidationError, json.JSONDecodeError):
        return False


def active_watch_session_ids() -> set[str]:
    try:
        with _connection() as conn:
            if conn is None:
                return set()
            return {row[0] for row in conn.execute("""
                SELECT DISTINCT created_by_session_id FROM schedule_jobs
                WHERE job_kind = 'async_watch' AND status = 'active'
                  AND created_by_session_id IS NOT NULL
            """)}
    except (OSError, sqlite3.Error, ScheduleValidationError):
        return set()


def session_has_active_watch(session_id) -> bool:
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        return bool(has_active_watch(session_id))
    except (OSError, sqlite3.Error, ScheduleValidationError):
        return False


def _active_watch_armed_times(session_id=None) -> dict[str, float]:
    sql = """
        SELECT created_by_session_id, created_at, watch_meta_json FROM schedule_jobs
        WHERE job_kind = 'async_watch' AND status = 'active'
          AND created_by_session_id IS NOT NULL
    """
    args = ()
    try:
        if session_id is not None:
            sql += ' AND created_by_session_id = ?'
            args = (_session_id(session_id, 'session_id'),)
        with _connection(query_only=True) as conn:
            if conn is None:
                return {}
            armed_times = {}
            for sid, created_at, meta_json in conn.execute(sql, args):
                armed_at = _watch_armed_at({
                    'created_at': created_at,
                    'watch_meta': json.loads(meta_json) if meta_json is not None else None,
                })
                armed_times[sid] = max(armed_times.get(sid, armed_at), armed_at)
            return armed_times
    except (OSError, sqlite3.Error, ScheduleValidationError, json.JSONDecodeError):
        return {}


def active_watch_armed_times() -> dict[str, float]:
    return _active_watch_armed_times()


def session_watch_armed_at(session_id) -> float | None:
    if not isinstance(session_id, str) or not session_id:
        return None
    return _active_watch_armed_times(session_id).get(session_id)


def _update_watch_metadata(conn, job, meta, **fields):
    _update(conn, 'schedule_jobs', 'job_id', job['job_id'],
            dict(fields, watch_meta_json=json.dumps(meta, ensure_ascii=False)))


def mark_watch_handoff(job_id, *, at=None, summary=None, team_controller_role_id=None,
                       team_escalated_to_coordinator=None, update_handoff_at=True,
                       team_inspector_role_id=None):
    _check_job_id(job_id)
    now = _now(at)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id, required=False)
        if job is None or job['job_kind'] != 'async_watch' or job['status'] != 'active':
            return None
        meta = dict(job['watch_meta'] or {})
        if update_handoff_at:
            meta['handoff_at'] = now
        _apply_watch_controller(meta, team_controller_role_id, team_escalated_to_coordinator)
        if isinstance(team_inspector_role_id, str) and team_inspector_role_id.strip():
            meta['team_inspector_role_id'] = team_inspector_role_id.strip()
        summary = (summary or '').strip()
        if summary and not (meta.get('summary') or '').strip():
            meta['summary'] = summary
        _update_watch_metadata(conn, job, meta, updated_at=now)
        return dict(job, watch_meta=meta, updated_at=now)


def _cancel_pending_watch_wakeups(conn, job, now, reason):
    _cancel_job_callbacks(conn, job['job_id'], now, reason)
    canceled = conn.execute(f"""
        UPDATE schedule_runs
        SET status = 'skipped', finished_at = ?, duration_ms = MAX(0, ROUND((? - started_at) * 1000)),
            summary = ?, notify_status = 'suppressed_canceled'
        WHERE job_id = ? AND {_PENDING_WATCH_WAKEUP}
          AND NOT EXISTS (SELECT 1 FROM schedule_callback_outbox cb WHERE cb.run_id = schedule_runs.run_id)
    """, (now, now, reason, job['job_id'])).rowcount
    if canceled:
        conn.execute("""
            UPDATE schedule_watch_chains SET wakeup_count = MAX(0, wakeup_count - ?) WHERE root_run_id = ?
        """, (canceled, job['root_run_id']))
        conn.execute("""
            UPDATE schedule_jobs SET wakeup_count = MAX(0, wakeup_count - ?) WHERE job_id = ?
        """, (canceled, job['job_id']))
    conn.execute(f"""UPDATE schedule_runs SET status='skipped', finished_at=?,
        duration_ms=MAX(0, ROUND((? - started_at)*1000)), summary=?, notify_status='suppressed_canceled'
        WHERE job_id=? AND {_PENDING_WATCH_WAKEUP}
        AND EXISTS (SELECT 1 FROM schedule_callback_outbox cb WHERE cb.run_id=schedule_runs.run_id
                    AND cb.status='canceled')""", (now, now, reason, job['job_id']))
    return canceled


def _pause_watch(conn, job, now, *, reason, paused_by, is_error=False, last_error=None):
    canceled = _cancel_pending_watch_wakeups(conn, job, now, reason or '异步守望已暂停')
    status = 'paused_error' if is_error else 'paused'
    if job['status'] == 'completed':
        if not canceled:
            return
        # A replacement may already own the dedupe key after this watch fired.
        conflict = conn.execute("""
            SELECT 1 FROM schedule_jobs WHERE job_kind = 'async_watch'
              AND created_by_session_id = ? AND dedupe_key = ? AND job_id != ?
              AND status IN ('active', 'paused', 'paused_error', 'callback_pending')
        """, (job['created_by_session_id'], job['dedupe_key'], job['job_id'])).fetchone()
        if conflict:
            return
        status = 'paused'
    meta = dict(job['watch_meta'], paused_by_user_at=now if status == 'paused' else None,
                paused_reason=reason, paused_by=paused_by)
    fields = dict(enabled=False, status=status, next_run_at=None, updated_at=now)
    if last_error is not None:
        fields['last_error'] = last_error
    _update_watch_metadata(conn, job, meta, **fields)


def has_active_job_for_session(session_ids):
    """Return True if any non-terminal schedule or async watch still targets one of `session_ids`."""
    candidates = {str(sid).strip() for sid in (session_ids or ()) if isinstance(sid, str) and sid.strip()}
    if not candidates:
        return False
    try:
        with _connection() as conn:
            if conn is None:
                return False
            placeholders = ','.join('?' for _ in candidates)
            if conn.execute(f"SELECT 1 FROM schedule_callback_outbox WHERE target_session_id IN ({placeholders}) "
                            "AND status IN ('pending','delivering','dead_letter') LIMIT 1", tuple(candidates)).fetchone():
                return True
            rows = conn.execute(
                """
                SELECT created_by_session_id, target_kind, target_config_json
                FROM schedule_jobs
                WHERE enabled = 1 OR status IN ('active', 'paused', 'paused_error', 'callback_pending')
                """
            ).fetchall()
    except sqlite3.Error:
        return False
    for row in rows:
        creator = (row['created_by_session_id'] or '').strip()
        if creator in candidates:
            return True
        try:
            cfg = json.loads(row['target_config_json'] or '{}')
        except ValueError:
            cfg = {}
        if not isinstance(cfg, dict):
            continue
        if row['target_kind'] in _WATCH_ESCALATING_KINDS:
            esc = cfg.get('escalate_target')
            cfg = esc.get('target_config') if isinstance(esc, dict) else {}
        target_sid = str((cfg or {}).get('session_id') or '').strip()
        if target_sid in candidates:
            return True
    return False


def pause_session_watches(session_id, *, reason, paused_by='user_followup', now=None):
    now = _now(now)
    with _connection(write=True) as conn:
        jobs = _watch_rows(conn, _session_id(session_id, 'session_id'), False, for_pause=True)
        for job in jobs:
            _pause_watch(conn, job, now, reason=reason, paused_by=paused_by)
        for job in jobs:
            job.update(_find_job(conn, job['job_id']))
            job['chain_wakeups'] = _chain(conn, job['root_run_id'])['wakeup_count']
        return jobs


_STAGNANT_META_KEYS = frozenset({
    'stagnant_judge_calls', 'stagnant_last_verdict', 'stagnant_last_reason', 'stagnant_verified_hashes',
    'stagnant_hash', 'stagnant_unavailable_calls', 'stagnant_last_checked_at',
}) | frozenset(getattr(watch_observer, 'STAGNANT_META_KEYS', ()))


def record_periodic_watch_check(job_id, *, run_id=None, request_id=None, checked_at=None,
                                summary='', outcome='still_waiting', complete=False):
    """Persist a host check result without spending a second wakeup budget."""
    _check_job_id(job_id)
    now = _now(checked_at)
    summary = str(summary or '').strip()
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id, required=False)
        if not job or not is_periodic_watch(job):
            return None
        meta = dict(job['watch_meta'])
        meta['last_check_at'] = now
        if summary:
            meta['last_check_excerpt'] = summary
        if request_id:
            meta['last_check_request_id'] = request_id
        if outcome == 'still_waiting':
            meta['handoff_at'] = now
        checks = list(meta.get('recent_checks') or [])
        # Completion can be observed both by the bridge and by the host watcher.
        checks = [item for item in checks if not (request_id and item.get('request_id') == request_id)]
        checks.append(dict(at=now, summary=summary, outcome=outcome, request_id=request_id))
        meta['recent_checks'] = checks[-20:]
        fields = dict(updated_at=now)
        if complete:
            fields.update(status='completed', enabled=False, next_run_at=None)
            _cancel_job_callbacks(conn, job_id, now, '守望已结束')
        _update_watch_metadata(conn, job, meta, **fields)
        if run_id or request_id:
            conditions, args = [], [summary, job_id]
            if run_id:
                conditions.append('run_id=?')
                args.append(run_id)
            if request_id:
                conditions.append('request_id=?')
                args.append(request_id)
            conn.execute("UPDATE schedule_runs SET summary=? WHERE job_id=? AND ("
                         + ' OR '.join(conditions) + ')', args)
        return _find_job(conn, job_id)


def record_watch_check(job_id, *, checked_at, excerpt='', meta_updates=None):
    _check_job_id(job_id)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id, required=False)
        if job is None or job['job_kind'] != 'async_watch':
            return None
        meta = job['watch_meta']
        digest = watch_observer.output_digest(excerpt)
        if digest:
            if not meta.get('baseline_output_hash'):
                meta['baseline_output_hash'] = digest
            stage_key = getattr(watch_observer, 'extract_stage_signature', lambda _: '')(excerpt)
            if stage_key:
                if not meta.get('baseline_stage_key'):
                    meta['baseline_stage_key'] = stage_key
                meta['last_stage_key'] = stage_key
            if digest != meta.get('last_output_hash'):
                meta.update(stagnant_hash=None, stagnant_judge_calls=0, stagnant_unavailable_calls=0,
                            stagnant_last_checked_at=None, stagnant_last_verdict=None, stagnant_last_reason='')
            if digest == meta.get('last_output_hash') and meta.get('last_change_at') is not None:
                meta['unchanged_checks'] = int(meta.get('unchanged_checks') or 0) + 1
            else:
                meta['last_output_hash'] = digest
                meta['unchanged_checks'] = 1
                meta['last_change_at'] = checked_at
        meta.update(check_count=meta['check_count'] + 1, last_check_at=checked_at, last_check_excerpt=excerpt[:2400])
        if _is_observe(job):
            _apply_observe_metadata(meta, meta_updates)
        if isinstance(meta_updates, dict):
            for key, value in meta_updates.items():
                if key in (_STAGNANT_META_KEYS | frozenset(getattr(watch_observer, 'STAGNANT_META_KEYS', ()))):
                    meta[key] = value
        _update_watch_metadata(conn, job, meta, updated_at=checked_at)
        return dict(job, updated_at=checked_at)


def update_watch_stagnant_meta(job_id, meta_updates, *, updated_at=None):
    _check_job_id(job_id)
    if not isinstance(meta_updates, dict) or not meta_updates:
        return None
    now = _now(updated_at)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id, required=False)
        if job is None or job['job_kind'] != 'async_watch':
            return None
        meta = job['watch_meta']
        for key, value in meta_updates.items():
            if key in (_STAGNANT_META_KEYS | frozenset(getattr(watch_observer, 'STAGNANT_META_KEYS', ()))):
                meta[key] = value
        _update_watch_metadata(conn, job, meta, updated_at=now)
        return dict(job, updated_at=now)


def _probe_pause_fields(job, error, paused_by='probe_error'):
    meta = dict(job['watch_meta'], paused_by=paused_by, paused_reason=error, paused_by_user_at=None)
    return {'status': 'paused_error', 'enabled': False, 'next_run_at': None, 'last_error': error,
            'watch_meta_json': json.dumps(meta, ensure_ascii=False)}


def _exhausted_probe_fields(job, run_id, error):
    fields = _probe_pause_fields(job, error)
    meta = json.loads(fields['watch_meta_json'])
    meta['probe_error_run_id'] = run_id
    fields.update(watch_meta_json=json.dumps(meta, ensure_ascii=False),
                  consecutive_failures=job['consecutive_failures'] + 1)
    return fields


def _watch_limit_fields(job, paused_by):
    meta = dict(job['watch_meta'], paused_by=paused_by, paused_reason=_WATCH_LIMIT_REASONS[paused_by],
                paused_by_user_at=None)
    return {'status': 'paused', 'enabled': False, 'next_run_at': None, 'last_error': None,
            'watch_meta_json': json.dumps(meta, ensure_ascii=False)}


def is_watch_parked(job):
    return job['status'] == 'paused' and (job['watch_meta'] or {}).get('paused_by') in _WATCH_LIMIT_REASONS


def consume_watch_wakeup(job_id, *, complete=True, final_error=None, now=None, run_id=None, trigger=None,
                         terminal_status='completed', paused_by=None):
    """Atomically spend chain budget and persist the callback intent, when running under the engine."""
    _check_job_id(job_id)
    _choose(terminal_status, ('completed', 'paused_error'), 'terminal_status')
    now = _now(now)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id, required=False)
        if job is None or job['job_kind'] != 'async_watch' or job['status'] != 'active':
            return None
        if run_id is not None:
            run = _find_run(conn, run_id, required=False)
            if not run or run['job_id'] != job_id or run['status'] != 'running' or run['watch_trigger']:
                return None
        chain = _chain(conn, job['root_run_id'])
        remaining = chain['remaining_wakeups']
        chain_expired = now >= chain['expires_at']
        if chain_expired or now >= job['expires_at']:
            trigger = 'expired' if chain_expired or remaining <= 1 else 'stage_expired'
            terminal_status, final_error = 'completed', None
        elif trigger == 'expired' and remaining > 0:
            # A concurrent extension can move the deadline before the expiry run consumes it.
            return None
        changes = {'updated_at': now, 'last_error': final_error}
        if remaining <= 0 and terminal_status == 'paused_error':
            changes.update(_exhausted_probe_fields(job, run_id, final_error))
        elif chain_expired or remaining <= 1:
            changes.update(_watch_limit_fields(job, 'limit_expired' if chain_expired else 'limit_wakeups'))
        elif terminal_status == 'paused_error':
            changes.update(_probe_pause_fields(job, final_error, paused_by or 'probe_error'))
            changes['consecutive_failures'] = job['consecutive_failures'] + 1
        elif complete or trigger == 'stage_expired':
            changes.update(status='completed', enabled=False, next_run_at=None)
        if remaining <= 0:
            _update(conn, 'schedule_jobs', 'job_id', job_id, changes)
            return None
        changes['wakeup_count'] = job['wakeup_count'] + 1
        count = chain['wakeup_count'] + 1
        _update(conn, 'schedule_watch_chains', 'root_run_id', job['root_run_id'], {'wakeup_count': count})
        _update(conn, 'schedule_jobs', 'job_id', job_id, changes)
        if run_id is not None:
            _update(conn, 'schedule_runs', 'run_id', run_id, {
                'watch_trigger': trigger, 'triggered_condition': trigger != 'probe_error',
            })
        return dict(_find_job(conn, job_id), chain_wakeups=count, remaining_wakeups=remaining - 1,
                    chain_expires_at=chain['expires_at'], stalled_wakeups=chain['stalled_wakeups'],
                    watch_trigger=trigger)


def _scheduled_key(job_id, scheduled_for):
    return f'{job_id}:{float(scheduled_for).hex()}'


def _new_run(job_id, scheduled_for, source, status, now):
    run_id = 'srun_' + secrets.token_hex(8)
    return {
        'run_id': run_id, 'job_id': job_id, 'scheduled_for': scheduled_for, 'trigger_source': source,
        'idempotency_key': run_id if source == 'manual' else _scheduled_key(job_id, scheduled_for),
        'status': status, 'started_at': now, 'finished_at': None if status == 'running' else now,
        'duration_ms': None if status == 'running' else 0,
    }


def _record_terminal(conn, job, run, now, *, effective_failure_threshold=None):
    changes = {
        'last_run_at': run['started_at'], 'last_run_status': run['status'], 'updated_at': now,
    }
    if job['last_run_at'] is not None and job['last_run_at'] > run['started_at']:
        changes.pop('last_run_at')
        changes.pop('last_run_status')
    status = run['status']
    is_watch = job['job_kind'] == 'async_watch'
    auto_paused = False
    if is_watch and job['status'] == 'callback_pending':
        pass
    elif is_watch and is_watch_parked(job):
        # Callback failures belong to the run and do not overwrite a budget parking reason.
        pass
    elif is_watch and run['watch_trigger'] == 'probe_error':
        # The callback intent already persisted the probe's failure and circuit breaker.
        auto_paused = job['status'] == 'paused_error'
    elif (is_watch and status == 'failed' and job['status'] == 'paused_error'
          and job['watch_meta'].get('probe_error_run_id') == run['run_id']):
        auto_paused = True  # This run's failure was already persisted atomically at budget exhaustion.
    elif status == 'failed':
        failures = job['consecutive_failures'] + 1
        changes.update(consecutive_failures=failures, last_error=run['error'])
        if failures >= (effective_failure_threshold or job['max_consecutive_failures']):
            if not is_watch:
                auto_paused = job['status'] != 'paused_error'
                changes.update(status='paused_error', enabled=False)
            elif job['status'] == 'active':
                auto_paused = True
                changes.update(_probe_pause_fields(job, run['error']))
            elif job['status'] == 'paused_error' and job['watch_meta'].get('paused_by') == 'probe_error':
                # An exhausted chain has no callback, but the failing probe still gets an error notice.
                auto_paused = failures == job['max_consecutive_failures']
    elif status in ('succeeded', 'triggered'):
        changes.update(consecutive_failures=0, last_error=None)
    if is_watch:
        if changes.get('status', job['status']) == 'active' and job['next_run_at'] is None:
            changes.update(status='completed', enabled=False)
    elif (run['trigger_source'] != 'manual' and job['schedule_kind'] == 'once' and job['next_run_at'] is None
            and changes.get('status', job['status']) != 'paused_error'):
        other_runs = conn.execute(
            "SELECT 1 FROM schedule_runs WHERE job_id = ? AND trigger_source != 'manual' AND status = 'running' LIMIT 1",
            (job['job_id'],),
        ).fetchone()
        if other_runs is None:
            changes.update(status='completed', enabled=False)
    _update(conn, 'schedule_jobs', 'job_id', job['job_id'], changes)
    return auto_paused


def claim_due_jobs(now):
    """Atomically advance due jobs. Return (claimed, recorded), both lists of (job, run) pairs."""
    claimed, recorded = [], []
    with _connection(write=True) as conn:
        due = conn.execute("""
            SELECT * FROM schedule_jobs
            WHERE status = 'active' AND enabled = 1 AND next_run_at <= ?
            ORDER BY next_run_at, job_id
        """, (now,)).fetchall()
        for row in due:
            job = _job(row)
            job_id = job['job_id']
            is_watch = job['job_kind'] == 'async_watch'
            if is_watch and conn.execute(
                "SELECT 1 FROM schedule_runs WHERE job_id = ? AND status = 'running' LIMIT 1", (job_id,),
            ).fetchone():
                # A check already in flight can itself yield the timeout callback.
                continue
            expired = is_watch and now >= job['expires_at']
            if expired or (is_watch and job['schedule_kind'] == 'once'):
                due_slot = job['expires_at'] if expired else job['next_run_at']
                decision = {
                    'action': 'run', 'scheduled_for': due_slot,
                    'trigger_source': 'misfire' if now - due_slot > 60 else 'scheduled',
                    'next_run_at': None if expired else job['expires_at'],
                }
            else:
                decision = schedule_cron.resolve_misfire(job, now_ts=now)
                decision['next_run_at'] = _cap_slot(decision['next_run_at'], job['expires_at'])
            status = {'run': 'running', 'skip': 'skipped', 'missed': 'missed'}[decision['action']]
            overlapping = status == 'running' and job['overlap_policy'] == 'skip' and conn.execute(
                "SELECT 1 FROM schedule_runs WHERE job_id = ? AND status = 'running' LIMIT 1", (job_id,),
            ).fetchone()
            if overlapping:
                status = 'skipped'
            run = _new_run(job_id, decision['scheduled_for'], decision['trigger_source'], status, now)
            if overlapping:
                run['summary'] = '上一轮仍在运行，按重叠策略跳过'
            job['next_run_at'] = decision['next_run_at']
            _update(conn, 'schedule_jobs', 'job_id', job_id, {'next_run_at': job['next_run_at'], 'updated_at': now})
            prior = conn.execute(
                'SELECT status FROM schedule_runs WHERE idempotency_key = ?', (run['idempotency_key'],),
            ).fetchone()
            if prior is not None:
                if job['schedule_kind'] == 'once' and prior['status'] != 'running':
                    _update(conn, 'schedule_jobs', 'job_id', job_id, {'status': 'completed', 'enabled': False})
                continue
            _insert(conn, 'schedule_runs', run)
            run = _find_run(conn, run['run_id'])
            if status == 'running':
                claimed.append((_find_job(conn, job_id), run))
            else:
                _record_terminal(conn, job, run, now)
                recorded.append((_find_job(conn, job_id), run))
    return claimed, recorded


def create_manual_run(job_id, *, now=None):
    _check_job_id(job_id)
    now = _now(now)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id)
        if job['job_kind'] == 'async_watch':
            if job['status'] != 'active':
                raise ScheduleValidationError('只有活跃的异步守望可立即执行', status=409)
            if conn.execute("SELECT 1 FROM schedule_runs WHERE job_id = ? AND status = 'running'",
                            (job_id,)).fetchone():
                raise ScheduleValidationError('异步守望已有运行中的检查或唤醒', status=409)
        run = _new_run(job_id, now, 'manual', 'running', now)
        _insert(conn, 'schedule_runs', run)
        return _find_run(conn, run['run_id'])


def update_run(run_id, **fields):
    """Update run metadata. Use finish_run to transition to a terminal status."""
    if fields.keys() - _RUN_FIELDS:
        raise ScheduleValidationError('update_run 仅支持更新运行元数据')
    with _connection(write=True) as conn:
        _find_run(conn, run_id)
        _update(conn, 'schedule_runs', 'run_id', run_id, fields)
        return _find_run(conn, run_id)


def claim_watch_wakeup(run_id, *, target_session_id, request_id):
    """Persist the dispatch reservation only if the queued wakeup still belongs to the engine."""
    with _connection(write=True) as conn:
        claimed = conn.execute(f"""
            UPDATE schedule_runs SET target_session_id = ?, request_id = ?
            WHERE run_id = ? AND {_PENDING_WATCH_WAKEUP} AND EXISTS (
                SELECT 1 FROM schedule_jobs WHERE job_id = schedule_runs.job_id
                    AND job_kind = 'async_watch' AND (
                        status != 'paused' OR json_extract(watch_meta_json, '$.paused_by')
                            IN ('limit_expired', 'limit_wakeups', 'limit_stalled')
                    )
            )
        """, (target_session_id, request_id, run_id)).rowcount
        return _find_run(conn, run_id) if claimed else None


def finish_run(run_id, *, status, summary=None, stdout_tail=None, stderr_tail=None, error=None, exit_code=None,
               triggered_condition=False, target_session_id=None, request_id=None, notify_status=None, now=None,
               effective_failure_threshold=None):
    """Set a terminal result once and return the run fields plus auto_paused."""
    _choose(status, _TERMINAL_RUNS, 'status')
    now = _now(now)
    with _connection(write=True) as conn:
        run = _find_run(conn, run_id)
        if run['status'] != 'running':
            return dict(run, auto_paused=False)

        metadata = {
            'summary': summary, 'stdout_tail': stdout_tail, 'stderr_tail': stderr_tail, 'error': error,
            'exit_code': exit_code, 'target_session_id': target_session_id, 'request_id': request_id,
            'notify_status': notify_status,
        }
        fields = {key: value for key, value in metadata.items() if value is not None}
        fields.update(
            status=status, finished_at=now, duration_ms=max(0, round((now - run['started_at']) * 1000)),
            triggered_condition=bool(triggered_condition or run['triggered_condition']),
        )
        _update(conn, 'schedule_runs', 'run_id', run_id, fields)
        run.update(fields)
        job = _find_job(conn, run['job_id'])
        auto_paused = _record_terminal(conn, job, run, now, effective_failure_threshold=effective_failure_threshold)
        return dict(run, auto_paused=auto_paused)


def list_runs(job_id=None, *, limit=50):
    if job_id is not None:
        _check_job_id(job_id)
    _integer(limit, 'limit', 0, 2**31 - 1)
    with _connection() as conn:
        if conn is None:
            return []
        if job_id is None:
            rows = conn.execute('SELECT * FROM schedule_runs ORDER BY started_at DESC, rowid DESC LIMIT ?', (limit,))
        else:
            rows = conn.execute(
                'SELECT * FROM schedule_runs WHERE job_id = ? ORDER BY started_at DESC, rowid DESC LIMIT ?',
                (job_id, limit),
            )
        return [_run(row) for row in rows]


def get_run(run_id):
    with _connection() as conn:
        if conn is None:
            return None
        return _find_run(conn, run_id, required=False)


def list_runs_with_jobs_for_session(session_id, request_ids=None, *, data_dir=None):
    """Read historical runs by target session or by a known transcript request ID."""
    ids = list(dict.fromkeys(value for value in request_ids or () if isinstance(value, str) and value))
    if not session_id and not ids:
        return []
    try:
        return _read_runs_with_jobs(session_id, ids, data_dir=data_dir)
    except (sqlite3.OperationalError, OSError) as exc:
        if isinstance(exc, sqlite3.OperationalError):
            message = str(exc).lower()
            if 'no such table' in message:
                return []
            if not any(reason in message for reason in (
                'disk i/o error', 'readonly database', 'unable to open database', 'database or disk is full',
            )):
                raise
    try:
        return _read_runs_with_jobs(session_id, ids, data_dir=data_dir, immutable=True)
    except (sqlite3.OperationalError, OSError):
        return []


def _read_runs_with_jobs(session_id, ids, *, data_dir=None, immutable=False):
    with _connection(data_dir=data_dir, query_only=True, immutable=immutable) as conn:
        if conn is None:
            return []
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            return []
        watch_fields = ', '.join(
            f'j.{name}' if version >= 2 else f'NULL AS {name}' for name in _WATCH_COLUMNS if name != 'dedupe_key'
        )
        query = f'''
            SELECT r.*, j.name, j.target_kind, j.target_config_json,
                   j.schedule_kind, j.cron_expr, j.interval_seconds, {watch_fields}
              FROM schedule_runs r JOIN schedule_jobs j ON j.job_id = r.job_id
        '''
        rows = {}
        if session_id:
            rows.update((row['run_id'], row) for row in conn.execute(
                query + ' WHERE r.target_session_id = ?', (session_id,),
            ))
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            placeholders = ','.join('?' for _ in chunk)
            rows.update((row['run_id'], row) for row in conn.execute(
                query + f' WHERE r.request_id IN ({placeholders})', chunk,
            ))
    runs = []
    for row in sorted(rows.values(), key=lambda row: (row['started_at'], row['run_id']), reverse=True):
        run = _run(row)
        run.setdefault('watch_trigger', None)
        run['job_kind'] = run['job_kind'] or 'schedule'
        run['target_config'] = json.loads(run.pop('target_config_json'))
        meta = run.pop('watch_meta_json')
        run['watch_meta'] = json.loads(meta) if meta is not None else None
        runs.append(run)
    return runs


def list_running_runs():
    with _connection() as conn:
        if conn is None:
            return []
        rows = conn.execute("SELECT * FROM schedule_runs WHERE status = 'running' ORDER BY started_at, rowid")
        return [_run(row) for row in rows]


# Callback intent and delivery are separate from probe execution and chain consumption.
def _callback_event(row):
    if row is None:
        return None
    event = dict(row)
    event['payload'] = json.loads(event['payload_json'])
    return event


def _find_callback(conn, event_id):
    return _callback_event(conn.execute(
        'SELECT * FROM schedule_callback_outbox WHERE event_id=?', (event_id,),
    ).fetchone())


def _latest_callback(conn, job_id):
    return _callback_event(conn.execute(
        'SELECT * FROM schedule_callback_outbox WHERE job_id=? ORDER BY created_at DESC, event_id DESC LIMIT 1',
        (job_id,),
    ).fetchone())


def _attach_callbacks(conn, jobs):
    # One batch read for list views (rather than opening nested transactions).
    by_job = {}
    ids = [job['job_id'] for job in jobs if job['job_kind'] == 'async_watch']
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        placeholders = ','.join('?' for _ in chunk)
        for row in conn.execute(f'SELECT * FROM schedule_callback_outbox WHERE job_id IN ({placeholders}) '
                                'ORDER BY created_at DESC, event_id DESC', chunk):
            by_job.setdefault(row['job_id'], row)
    for job in jobs:
        row = by_job.get(job['job_id']) if job['job_kind'] == 'async_watch' else None
        if row is None:
            continue
        payload = json.loads(row['payload_json'])
        job['pending_callback'] = {key: row[key] for key in (
            'event_id', 'status', 'trigger', 'wait_reason', 'attempt_count', 'max_attempts',
            'next_attempt_at', 'last_error',
        )}
        job['pending_callback'].update(
            excerpt=payload.get('excerpt') or '',
            needs_confirm_unarchive=row['status'] == 'dead_letter' and (bool(payload.get('needs_confirm_unarchive'))
                or row['wait_reason'] == 'archived_needs_confirm'),
            needs_confirm_restore_worktree=row['status'] == 'dead_letter' and (bool(payload.get('needs_confirm_restore_worktree'))
                or row['wait_reason'] == 'worktree_cleaned_needs_confirm'),
            feishu_notify_status=payload.get('feishu_notify_status'),
        )


def get_callback_event(event_id):
    with _connection() as conn:
        return _find_callback(conn, event_id) if conn is not None else None


def list_callback_events(*, status=None):
    with _connection() as conn:
        if conn is None:
            return []
        sql = 'SELECT * FROM schedule_callback_outbox'
        args = ()
        if status is not None:
            sql += ' WHERE status=?'
            args = (status,)
        return [_callback_event(row) for row in conn.execute(sql + ' ORDER BY created_at, event_id', args)]


def enqueue_watch_callback(job_id, *, run_id, trigger, target_session_id, payload,
                           terminal_status='completed', final_error=None, now=None):
    _check_job_id(job_id)
    _session_id(target_session_id, 'target_session_id')
    _choose(terminal_status, ('completed', 'paused_error'), 'terminal_status')
    now = _now(now)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id, required=False)
        run = _find_run(conn, run_id, required=False)
        statuses = ('active', 'callback_pending') if job and is_periodic_watch(job) else ('active',)
        if (not job or job['job_kind'] != 'async_watch' or job['status'] not in statuses or not run
                or run['job_id'] != job_id or run['status'] != 'running' or run['watch_trigger']):
            return None
        if is_periodic_watch(job):
            if conn.execute("SELECT 1 FROM schedule_callback_outbox cb JOIN schedule_runs r ON r.run_id=cb.run_id "
                            "WHERE cb.job_id=? AND (cb.status IN ('delivering','dead_letter') "
                            "OR cb.status='pending' AND r.request_id IS NOT NULL)", (job_id,)).fetchone():
                return None
            stale = [row['run_id'] for row in conn.execute(
                "SELECT run_id FROM schedule_callback_outbox WHERE job_id=? AND status='pending'", (job_id,))]
            conn.execute("UPDATE schedule_callback_outbox SET status='canceled', updated_at=?, "
                         "next_attempt_at=NULL, wait_reason='superseded' WHERE job_id=? AND status='pending'",
                         (now, job_id))
            for stale_id in stale:
                conn.execute("UPDATE schedule_runs SET status='canceled', finished_at=?, "
                             "notify_status='suppressed_canceled', summary='已由最新巡检替代' "
                             "WHERE run_id=? AND status='running' AND request_id IS NULL", (now, stale_id))
        chain = _chain(conn, job['root_run_id'])
        remaining = chain['remaining_wakeups']
        reserved = conn.execute("SELECT COUNT(*) FROM schedule_callback_outbox WHERE root_run_id=? "
                                "AND status IN ('pending','delivering','dead_letter')", (job['root_run_id'],)).fetchone()[0]
        expired = now >= chain['expires_at']
        if remaining <= reserved:
            fields = (_exhausted_probe_fields(job, run_id, final_error) if terminal_status == 'paused_error'
                      else _watch_limit_fields(job, 'limit_expired' if expired else 'limit_wakeups'))
            _update(conn, 'schedule_jobs', 'job_id', job_id, dict(fields, updated_at=now))
            return None
        if expired or now >= job['expires_at']:
            trigger = 'expired' if expired or remaining <= 1 else 'stage_expired'
            terminal_status, final_error = 'completed', None
        elif trigger == 'expired' and not (is_periodic_watch(job) and remaining <= 1):
            return None  # concurrent extension won
        body = dict(payload, terminal_status=terminal_status, final_error=final_error)
        event_id = 'wevt_' + secrets.token_hex(8)
        _insert(conn, 'schedule_callback_outbox', dict(
            event_id=event_id, idempotency_key=f'{job_id}:{run_id}:{trigger}', job_id=job_id, run_id=run_id,
            root_run_id=job['root_run_id'], trigger=trigger, target_session_id=target_session_id,
            payload_json=json.dumps(body, ensure_ascii=False), status='pending',
            next_attempt_at=now, created_at=now, updated_at=now,
        ))
        _update(conn, 'schedule_jobs', 'job_id', job_id, dict(
            status='callback_pending', enabled=False, next_run_at=None, updated_at=now, last_error=final_error,
        ))
        _update(conn, 'schedule_runs', 'run_id', run_id, dict(
            watch_trigger=trigger, triggered_condition=trigger != 'probe_error',
        ))
        return _find_job(conn, job_id), _find_callback(conn, event_id)


def claim_due_callback_events(now, *, session_id=None):
    with _connection(write=True) as conn:
        sql = "SELECT event_id FROM schedule_callback_outbox WHERE status='pending'"
        args = []
        if session_id is None:
            sql += ' AND (next_attempt_at IS NULL OR next_attempt_at<=?)'
            args.append(now)
        else:
            sql += " AND target_session_id=? AND wait_reason IN (?, ?)"
            args.extend((session_id, *_IDLE_DEFER_REASONS))
        sql += " AND EXISTS (SELECT 1 FROM schedule_jobs j WHERE j.job_id=schedule_callback_outbox.job_id AND j.status='callback_pending') ORDER BY created_at"
        ids = [row['event_id'] for row in conn.execute(sql, args)]
        for event_id in ids:
            _update(conn, 'schedule_callback_outbox', 'event_id', event_id, dict(status='delivering', updated_at=now))
        return [_find_callback(conn, eid) for eid in ids]


def claim_callback_event(event_id, *, now=None):
    now = _now(now)
    with _connection(write=True) as conn:
        changed = conn.execute("""UPDATE schedule_callback_outbox SET status='delivering', updated_at=?
            WHERE event_id=? AND status='pending' AND (next_attempt_at IS NULL OR next_attempt_at<=?)
            AND EXISTS (SELECT 1 FROM schedule_jobs j WHERE j.job_id=schedule_callback_outbox.job_id
                        AND j.status='callback_pending')""", (now, event_id, now)).rowcount
        return _find_callback(conn, event_id) if changed else None


def reset_inflight_callback_events(*, now=None):
    now = _now(now)
    with _connection(write=True) as conn:
        return conn.execute("""UPDATE schedule_callback_outbox SET status='pending', next_attempt_at=?, updated_at=?
            WHERE status='delivering'""", (now, now)).rowcount


def ack_watch_callback(event_id, *, target_session_id, request_id, now=None):
    _session_id(target_session_id, 'target_session_id')
    _required_text(request_id, 'request_id', maximum=256)
    now = _now(now)
    with _connection(write=True) as conn:
        event = _find_callback(conn, event_id)
        if not event:
            return None
        job = _find_job(conn, event['job_id'], required=False)
        if not job:
            return None
        if event['status'] == 'delivered':
            return job, event
        reserved_run = _find_run(conn, event['run_id'])
        canceled_after_admission = (event['status'] == 'canceled' and reserved_run['status'] == 'running'
                                   and reserved_run.get('request_id') == request_id and bool(request_id))
        if not canceled_after_admission and (event['status'] not in ('delivering', 'pending') or job['status'] != 'callback_pending'):
            return None
        chain = _chain(conn, job['root_run_id'])
        final_error = event['payload'].get('final_error')
        changes = dict(status='completed', enabled=False, next_run_at=None, updated_at=now,
                       wakeup_count=job['wakeup_count'] + 1, last_error=None)
        if now >= chain['expires_at'] or chain['remaining_wakeups'] <= 1:
            changes.update(_watch_limit_fields(job, 'limit_expired' if now >= chain['expires_at'] else 'limit_wakeups'))
        elif event['trigger'] == 'probe_error':
            changes.update(_probe_pause_fields(job, final_error))
            changes['consecutive_failures'] = job['consecutive_failures'] + 1
        if (is_periodic_watch(job) and event['trigger'] == 'periodic_check'
                and not canceled_after_admission and now < chain['expires_at']
                and now < job['expires_at'] and chain['remaining_wakeups'] > 1):
            meta = dict(job['watch_meta'])
            meta['check_count'] = meta.get('check_count', 0) + 1
            meta.update(last_check_at=now, last_check_request_id=request_id)
            backoff = meta.get('backoff_intervals') or []
            delay = backoff[min(meta['check_count'] - 1, len(backoff) - 1)] if backoff else job['interval_seconds']
            changes.update(status='active', enabled=True,
                           next_run_at=min(now + delay, job['expires_at'], chain['expires_at']),
                           watch_meta_json=json.dumps(meta, ensure_ascii=False))
        if canceled_after_admission:
            changes.update(status=job['status'], watch_meta_json=json.dumps(job['watch_meta'], ensure_ascii=False))
        if event['payload'].get('legacy_budget_consumed'):
            changes['wakeup_count'] = job['wakeup_count']
        _update(conn, 'schedule_jobs', 'job_id', job['job_id'], changes)
        if not event['payload'].get('legacy_budget_consumed'):
            conn.execute('UPDATE schedule_watch_chains SET wakeup_count=wakeup_count+1 WHERE root_run_id=?',
                         (job['root_run_id'],))
        _update(conn, 'schedule_callback_outbox', 'event_id', event_id, dict(
            status='delivered', delivered_request_id=request_id, delivered_session_id=target_session_id,
            delivered_at=now, updated_at=now, wait_reason='', last_error=None, next_attempt_at=None,
        ))
        _update(conn, 'schedule_runs', 'run_id', event['run_id'], dict(target_session_id=target_session_id,
                request_id=request_id))
        # Commit run settlement in the same transaction as consumption. A crash cannot leave an acked run running.
        run = _find_run(conn, event['run_id'])
        if run['status'] == 'running':
            _update(conn, 'schedule_runs', 'run_id', run['run_id'], dict(
                status='failed' if event['trigger'] == 'probe_error' else 'succeeded',
                finished_at=now, duration_ms=max(0, round((now-run['started_at'])*1000)),
                error=final_error, notify_status='suppressed_acked',
            ))
            _update(conn, 'schedule_jobs', 'job_id', job['job_id'], dict(
                last_run_at=run['started_at'], last_run_status='failed' if event['trigger'] == 'probe_error' else 'succeeded'))
        return _find_job(conn, job['job_id']), _find_callback(conn, event_id)


def defer_watch_callback(event_id, *, wait_reason, next_attempt_at, error=None, increment_attempt=True, now=None):
    now = _now(now)
    with _connection(write=True) as conn:
        event = _find_callback(conn, event_id)
        if not event or event['status'] != 'delivering':
            return None
        increment_attempt = increment_attempt and wait_reason not in _IDLE_DEFER_REASONS
        attempts = event['attempt_count'] + int(increment_attempt)
        exhausted = increment_attempt and attempts >= event['max_attempts']
        _update(conn, 'schedule_callback_outbox', 'event_id', event_id, dict(
            status='dead_letter' if exhausted else 'pending',
            wait_reason='retry_exhausted' if exhausted else wait_reason,
            next_attempt_at=None if exhausted else next_attempt_at, last_error=error,
            attempt_count=attempts, updated_at=now,
        ))
        if error:
            _update(conn, 'schedule_jobs', 'job_id', event['job_id'], dict(last_error=error, updated_at=now))
        return _find_callback(conn, event_id)


def dead_letter_watch_callback(event_id, *, wait_reason, error, now=None, feishu_notify_status=None):
    now = _now(now)
    with _connection(write=True) as conn:
        event = _find_callback(conn, event_id)
        if not event or event['status'] in ('delivered', 'canceled'):
            return None
        body = event['payload']
        if feishu_notify_status is not None:
            body['feishu_notify_status'] = feishu_notify_status
        _update(conn, 'schedule_callback_outbox', 'event_id', event_id, dict(
            status='dead_letter', wait_reason=wait_reason, last_error=error, next_attempt_at=None, updated_at=now,
            payload_json=json.dumps(body, ensure_ascii=False),
        ))
        _update(conn, 'schedule_jobs', 'job_id', event['job_id'], dict(
            status='callback_pending', enabled=False, next_run_at=None, last_error=error, updated_at=now,
        ))
        return _find_callback(conn, event_id)


def rearm_watch_callback(job_id, *, allow_unarchive=False, allow_restore_worktree=False, now=None):
    if type(allow_unarchive) is not bool or type(allow_restore_worktree) is not bool:
        raise ScheduleValidationError('恢复确认必须为布尔值')
    now = _now(now)
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id)
        event = _latest_callback(conn, job_id)
        if job['status'] != 'callback_pending' or not event or event['status'] not in ('dead_letter', 'pending'):
            raise ScheduleValidationError('当前守望没有可重投的回调', status=409)
        body = dict(event['payload'])
        body.update(allow_unarchive=bool(body.get('allow_unarchive')) or allow_unarchive,
                    allow_restore_worktree=bool(body.get('allow_restore_worktree')) or allow_restore_worktree)
        for key in ('needs_confirm_unarchive', 'needs_confirm_restore_worktree'):
            body.pop(key, None)
        _update(conn, 'schedule_callback_outbox', 'event_id', event['event_id'], dict(
            status='pending', attempt_count=0, next_attempt_at=now, wait_reason='', last_error=None,
            payload_json=json.dumps(body, ensure_ascii=False), updated_at=now,
            delivered_request_id=None, delivered_session_id=None,
        ))
        _update(conn, 'schedule_runs', 'run_id', event['run_id'], dict(request_id=None))
        _update(conn, 'schedule_jobs', 'job_id', job_id, dict(last_error=None, updated_at=now))
        return _find_job(conn, job_id), _find_callback(conn, event['event_id'])


def transfer_watch_callback_target(job_id, *, target_session_id=None, new_session_config=None, now=None):
    now = _now(now)
    if target_session_id:
        _session_id(target_session_id, 'target_session_id')
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id)
        event = _latest_callback(conn, job_id)
        if job['status'] != 'callback_pending' or not event or event['status'] not in ('dead_letter', 'pending'):
            raise ScheduleValidationError('当前回调不可转交', status=409)
        body = dict(event['payload'], allow_unarchive=False, allow_restore_worktree=False)
        body.pop('needs_confirm_unarchive', None)
        body.pop('needs_confirm_restore_worktree', None)
        body.pop('new_session_config', None)
        body.pop('new_session_launch_id', None)
        body.pop('new_session_launch_started_at', None)
        if new_session_config:
            body['new_session_config'] = new_session_config
        _update(conn, 'schedule_callback_outbox', 'event_id', event['event_id'], dict(
            target_session_id=target_session_id or event['target_session_id'],
            payload_json=json.dumps(body, ensure_ascii=False), status='pending', attempt_count=0,
            wait_reason='', last_error=None, next_attempt_at=now, updated_at=now,
            delivered_request_id=None, delivered_session_id=None,
        ))
        _update(conn, 'schedule_runs', 'run_id', event['run_id'], dict(request_id=None))
        _update(conn, 'schedule_jobs', 'job_id', job_id, dict(last_error=None, updated_at=now))
        return _find_job(conn, job_id), _find_callback(conn, event['event_id'])


def _cancel_job_callbacks(conn, job_id, now, reason):
    return conn.execute("""UPDATE schedule_callback_outbox SET status='canceled', wait_reason=?, updated_at=?,
        next_attempt_at=NULL WHERE job_id=? AND status IN ('pending','delivering','dead_letter')""",
        (reason, now, job_id)).rowcount


def cancel_job_callbacks(job_id, *, reason='paused_or_deleted', now=None):
    with _connection(write=True) as conn:
        return _cancel_job_callbacks(conn, job_id, _now(now), reason)


def update_callback_payload(event_id, fields):
    with _connection(write=True) as conn:
        event = _find_callback(conn, event_id)
        if not event or event['status'] not in ('pending', 'delivering', 'dead_letter'):
            return event
        body = dict(event['payload'], **fields)
        _update(conn, 'schedule_callback_outbox', 'event_id', event_id,
                dict(payload_json=json.dumps(body, ensure_ascii=False)))
        return _find_callback(conn, event_id)


def defer_transient_watch_probe(job_id, *, next_run_at, now):
    with _connection(write=True) as conn:
        job = _find_job(conn, job_id, required=False)
        if job and job['job_kind'] == 'async_watch' and job['status'] == 'active':
            _update(conn, 'schedule_jobs', 'job_id', job_id, dict(
                next_run_at=min(next_run_at, job['expires_at']), updated_at=now,
            ))


def set_callback_target(event_id, target_session_id):
    with _connection(write=True) as conn:
        conn.execute("UPDATE schedule_callback_outbox SET target_session_id=? WHERE event_id=? AND status='delivering'",
                     (target_session_id, event_id))



def adopt_legacy_watch_callback(job_id, *, run_id, target_session_id, payload, now=None):
    """Migrate a pre-outbox, already-consumed callback without consuming its budget twice."""
    now = _now(now)
    with _connection(write=True) as conn:
        job, run = _find_job(conn, job_id), _find_run(conn, run_id)
        if (job['job_kind'] != 'async_watch' or run['status'] != 'running' or not run['watch_trigger']
                or job['status'] == 'callback_pending' or job['status'] == 'paused' and not is_watch_parked(job)):
            return None
        event_id = 'wevt_' + secrets.token_hex(8)
        _insert(conn, 'schedule_callback_outbox', dict(
            event_id=event_id, idempotency_key=f"{job_id}:{run_id}:{run['watch_trigger']}", job_id=job_id,
            run_id=run_id, root_run_id=job['root_run_id'], trigger=run['watch_trigger'],
            target_session_id=target_session_id, status='pending', next_attempt_at=now, created_at=now, updated_at=now,
            payload_json=json.dumps(dict(payload, legacy_budget_consumed=True, final_error=run.get('error')), ensure_ascii=False),
        ))
        _update(conn, 'schedule_jobs', 'job_id', job_id, dict(status='callback_pending', enabled=False, next_run_at=None))
        return _find_job(conn, job_id), _find_callback(conn, event_id)
