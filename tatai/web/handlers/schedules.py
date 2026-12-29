"""HTTP management of Tower's native schedules."""

from contextlib import contextmanager
from datetime import datetime
import logging
import re
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit

from tatai.core import schedule_cron, schedule_store, teams, watch_observer

_LOG = logging.getLogger(__name__)
_MAX_JOB_BODY = 1024 * 1024
_MAX_PREVIEW_BODY = 16 * 1024
_MAX_ACTION_BODY = 8 * 1024
_PREVIEW_FIELDS = frozenset({
    'schedule_kind', 'run_at', 'delay_seconds', 'cron_expr', 'interval_seconds', 'timezone', 'quiet_hours',
})


def _notify_todo_sink(board, method_name, *args, **kwargs):
    try:
        fn = getattr(board, 'notify_todo_sink', None)
        if callable(fn):
            fn(method_name, *args, **kwargs)
    except Exception:
        pass


def _query(path, *allowed):
    try:
        params = parse_qs(urlsplit(path).query, keep_blank_values=True, max_num_fields=16)
    except ValueError as exc:
        raise schedule_store.ScheduleValidationError('无效的查询参数') from exc
    if params.keys() - set(allowed) or any(len(values) != 1 for values in params.values()):
        raise schedule_store.ScheduleValidationError('查询参数未知或重复')
    return {key: values[0] for key, values in params.items()}


def _run_limit(params):
    value = params.get('limit', '50')
    if not re.fullmatch(r'[0-9]{1,3}', value) or not 1 <= int(value) <= 200:
        raise schedule_store.ScheduleValidationError('limit 必须是 1–200 之间的整数')
    return int(value)


def _job_or_404(job_id, *, include_script=False):
    job = schedule_store.get_job(job_id, include_script=include_script)
    if job is None:
        raise schedule_store.ScheduleValidationError('定时任务不存在', status=404)
    return job


def _public_job(board, job):
    if not isinstance(job, dict):
        return job
    from tatai.web.summary import periodic_watch_fields
    sid = _watch_target_session_id(job) or job.get('created_by_session_id')
    return dict(job, **periodic_watch_fields(
        job, task=board.sessions.get(sid), followup=board.followups.get(sid), session_id=sid,
        data_dir=getattr(board, 'data_dir', None),
    ))


def _job_preview(job):
    first = job.get('next_run_at')
    if first is None:
        return []
    zone, _ = schedule_cron.resolve_timezone(job['timezone'])
    preview = [
        {'scheduled_for': first, 'local_iso': datetime.fromtimestamp(first, zone).isoformat()},
        *schedule_cron.preview_next_runs(job, now_ts=first, count=4),
    ]
    expires_at = job.get('expires_at')
    if expires_at is not None:
        if job['schedule_kind'] == 'once':
            return preview[:1]
        preview = [item for item in preview if item['scheduled_for'] < expires_at]
        if len(preview) < 5:
            preview.append({'scheduled_for': expires_at, 'local_iso': datetime.fromtimestamp(expires_at, zone).isoformat()})
    return preview


def _preview(payload):
    count = payload.pop('count', 5)
    if type(count) is not int or not 1 <= count <= 20:
        raise schedule_store.ScheduleValidationError('count 必须是 1–20 之间的整数')
    if payload.keys() - _PREVIEW_FIELDS:
        raise schedule_store.ScheduleValidationError('预览仅接受定时规则字段')
    if payload.get('schedule_kind') not in ('once', 'cron', 'interval'):
        raise schedule_store.ScheduleValidationError('schedule_kind 必须是 once、cron 或 interval')
    now = time.time()
    spec = dict(payload)
    # Share creation's timing validation without inventing a target for the preview.
    schedule_store._validate_timing(spec, payload, existing=None, now=now)
    return {'next_runs': schedule_cron.preview_next_runs(spec, now_ts=now, count=count), 'timezone': spec['timezone']}


def _resolve_owning_team_root(sid):
    if not isinstance(sid, str) or not sid.strip():
        return sid
    clean = sid.strip()
    if teams.is_team_session(clean):
        return clean
    owner = teams.root_for_worker_session(clean)
    if owner and teams.is_team_session(owner):
        return owner
    return clean


def _normalize_team_worker_target(payload):
    """Re-home team sub-worker session IDs to their owning team root session."""
    if not isinstance(payload, dict):
        return
    creator = payload.get('created_by_session_id')
    if isinstance(creator, str) and creator.strip():
        payload['created_by_session_id'] = _resolve_owning_team_root(creator)
    config = payload.get('target_config')
    if not isinstance(config, dict):
        return
    if payload.get('target_kind') in ('script_check', 'session_watch'):
        escalation = config.get('escalate_target')
        esc_cfg = escalation.get('target_config') if isinstance(escalation, dict) else None
        if isinstance(esc_cfg, dict) and isinstance(esc_cfg.get('session_id'), str) and esc_cfg['session_id'].strip():
            esc_cfg['session_id'] = _resolve_owning_team_root(esc_cfg['session_id'])
        if payload.get('target_kind') == 'session_watch' and isinstance(config.get('watch_session_id'), str) and config['watch_session_id'].strip():
            config['watch_session_id'] = _resolve_owning_team_root(config['watch_session_id'])
    elif isinstance(config.get('session_id'), str) and config['session_id'].strip():
        config['session_id'] = _resolve_owning_team_root(config['session_id'])


def _watch_target_session_id(payload):
    if payload.get('job_kind') != 'async_watch':
        return None
    config = payload.get('target_config')
    if isinstance(config, dict) and payload.get('target_kind') in ('script_check', 'session_watch'):
        escalation = config.get('escalate_target')
        config = escalation.get('target_config') if isinstance(escalation, dict) else None
    return config.get('session_id') if isinstance(config, dict) else None


def _notify_watch_job(board, job, event_kind, *, status=None):
    if job and job.get('job_kind') == 'async_watch':
        sid = _watch_target_session_id(job) or job.get('created_by_session_id')
        if sid:
            _notify_todo_sink(board, 'notify_watch_changed', sid, job_id=job['job_id'],
                              status=status or job.get('status'), event_kind=event_kind)


def _inherit_spawn_depth(payload, board):
    sid = payload.get('created_by_session_id')
    if sid is None:
        sid = _watch_target_session_id(payload)
    depth = payload.get('spawn_depth', 0)
    if not isinstance(sid, str) or not sid or type(depth) is not int or depth < 0:
        return {}
    with board.lock:
        request_id = (board.followups.get(sid) or {}).get('client_request_id')
    config = payload.get('target_config') if isinstance(payload.get('target_config'), dict) else {}
    target_sid = config.get('session_id').strip() if isinstance(config.get('session_id'), str) else ''
    is_peer_once_followup = (
        payload.get('job_kind', 'schedule') == 'schedule'
        and payload.get('schedule_kind') == 'once'
        and payload.get('target_kind') == 'session_followup'
        and bool(target_sid) and target_sid != sid
    )
    lineage = {}
    for run in schedule_store.list_running_runs():
        if run['target_session_id'] == sid and (not request_id or run['request_id'] == request_id):
            parent = schedule_store.get_job(run['job_id'])
            if parent is not None:
                if parent['job_kind'] == 'async_watch' and is_peer_once_followup:
                    # A bounded async_watch chain already caps wakeups and lifetime; allow one-shot
                    # peer dispatches at depth 1 without letting the peer bounce back recursively.
                    depth = max(depth, 1)
                else:
                    depth = max(depth, parent['spawn_depth'] + 1)
                payload['root_run_id'] = parent['root_run_id'] or run['run_id']
                lineage = {'parent_job_id': parent['job_id'], 'parent_run_id': run['run_id']}
    payload['spawn_depth'] = depth
    return lineage


def _pop_preflight(payload):
    enabled = payload.pop('preflight', False)
    if type(enabled) is not bool:
        raise schedule_store.ScheduleValidationError('preflight 必须为布尔值')
    return enabled


class ScheduleHandlers:
    @contextmanager
    def _schedule_errors(self):
        try:
            yield
        except schedule_store.WatchStalledError as exc:
            self._schedule_changed()
            self.send_json(exc.status, {'error': str(exc)})
        except schedule_store.ScheduleValidationError as exc:
            self.send_json(exc.status, {'error': str(exc)})
        except (OSError, sqlite3.DatabaseError, UnicodeError) as exc:
            _LOG.warning('Schedule request failed (%s)', type(exc).__name__)
            self.send_json(503, {'error': '定时任务存储暂不可用'})

    def _read_schedule_json(self, limit, *, allow_empty=False):
        if not self.valid_write_origin():
            raise schedule_store.ScheduleValidationError('请求来源无效', status=403)
        if self.headers.get('Transfer-Encoding') is not None:
            raise schedule_store.ScheduleValidationError('无效的请求体编码')
        if allow_empty and self.headers.get('Content-Length', '0') == '0':
            return {}
        try:
            body = self.read_browser_json(limit)
        except (ValueError, RecursionError) as exc:
            raise schedule_store.ScheduleValidationError('请求体必须为有效的 JSON 对象，且不得超过大小限制') from exc
        if not isinstance(body, dict):
            raise schedule_store.ScheduleValidationError('请求体必须为 JSON 对象')
        return body

    def _schedule_changed(self):
        self.server.scheduler_engine().notify_changed()
        self.server.bump_event_seq()

    def _schedule_preflight(self, payload, *, existing=None):
        from tatai.core.schedule_engine import _watch_session_cwd, preflight_script_check, preflight_session_watch

        fields = schedule_store.validate_job_payload(payload, is_update=existing is not None, existing=existing)
        if fields['target_kind'] == 'session_watch':
            result = preflight_session_watch(self.server, fields)
            status = result['status']
            settlement = result['settlement']
            detail = {
                'exit_code': result['exit_code'], 'stdout_tail': result['stdout_tail'],
                'stderr_tail': '', 'outcome': {'succeeded': 'pending', 'failed': 'probe_error'}.get(status, status),
                'settlement': settlement,
            }
            body = {'preflight': detail}
            if status == 'failed':
                detail['error'] = result['error']
                self.send_json(422, dict(body, error=result['error']))
                return False, body, '', None
            if status == 'triggered':
                error = f'目标会话已处于收口/阻塞状态（{settlement["state"]}：{settlement["reason"]}），可直接读取结果。'
                error += '确需跳过预检可传 --no-preflight。'
                self.send_json(409, dict(body, error=error))
                return False, body, '', None
            return True, body, detail['stdout_tail'], None
        if fields['target_kind'] != 'script_check':
            return True, {}, '', None
        source = fields.get('script_content')
        is_watch = fields['job_kind'] == 'async_watch'
        if source is None and existing is not None:
            script_type = fields['target_config']['script_type']
            source = schedule_store.read_managed_script(existing['job_id'], script_type)
            if source is not None:
                schedule_store._validate_script(source, script_type, is_watch=is_watch)
        options = {}
        if source is not None and is_watch and fields['target_config']['condition'] == watch_observer.OBSERVE_CONDITION:
            options.update(
                cwd_hint=_watch_session_cwd(self.server, fields['created_by_session_id']),
                observation_judge=getattr(self.server.scheduler_engine(), 'observation_judge', None),
            )
        result = preflight_script_check(fields, source, **options) if source is not None else {
            'status': 'failed', 'exit_code': None, 'stdout_tail': '', 'stderr_tail': '', 'error': '托管巡检脚本不存在',
        }
        status = result['status']
        detail = {key: result[key] for key in ('exit_code', 'stdout_tail', 'stderr_tail')}
        detail['outcome'] = {'succeeded': 'pending', 'failed': 'probe_error'}.get(status, status)
        for source_key, detail_key in (('observe_state', 'state_key'), ('observe_verdict', 'verdict'),
                                       ('observe_reason', 'reason')):
            if source_key in result:
                detail[detail_key] = result[source_key]
        if result.get('observe_unverified'):
            detail.update(outcome='pending_unverified', warning=result.get('observe_reason', ''))
        body = {'preflight': detail}
        if status == 'failed':
            detail['error'] = result['error']
            self.send_json(422, dict(body, error=result['error']))
            return False, body, '', None
        if status == 'triggered' and is_watch:
            if 'observe_verdict' in result:
                error = '守望预检判定外部作业已结束。请核对状态并获取结果。'
            else:
                error = '守望探针预检已命中。若外部作业已完成，请直接获取结果。若条件写反，请修正探针。'
            error += '确需跳过预检可传 --no-preflight。'
            if result.get('observe_reason'):
                error += ' 裁决原因：' + result['observe_reason']
            self.send_json(409, dict(body, error=error))
            return False, body, '', None
        excerpt = result.get('observe_excerpt')
        if excerpt is None:
            excerpt = '\n'.join(tail.strip() for tail in (detail['stdout_tail'], detail['stderr_tail']) if tail.strip())
        return True, body, excerpt, result.get('observe_meta')

    def get_schedule_jobs(self, path, match):
        with self._schedule_errors():
            params = _query(self.path, 'session_id', 'status', 'job_kind', 'root_run_id')
            if 'status' in params and params['status'] not in (
                    'active', 'paused', 'paused_error', 'callback_pending', 'completed'):
                raise schedule_store.ScheduleValidationError('无效的任务状态')
            self.send_json(200, {
                'jobs': [_public_job(self.server, job) for job in schedule_store.list_jobs(**params)],
                'summary': schedule_store.summary_counts(),
                'timezone': schedule_cron.resolve_timezone()[1],
            })

    def post_schedule_job(self, path, match):
        with self._schedule_errors():
            payload = self._read_schedule_json(_MAX_JOB_BODY)
            _normalize_team_worker_target(payload)
            preflight = _pop_preflight(payload)
            lineage = _inherit_spawn_depth(payload, self.server)
            accepted, result, excerpt, meta = self._schedule_preflight(payload) if preflight else (True, {}, '', None)
            if not accepted:
                return
            controller, escalated = None, False
            sid = _watch_target_session_id(payload)
            if sid and (info := teams.get_team_session(sid, allow_migration=False)):
                if info['state'].get('enabled', True) is True:
                    controller, escalated = teams.resolve_active_controller_state(info['config'], info['state'])
            job = schedule_store.create_job(
                payload, preflight_excerpt=excerpt, preflight_meta=meta, **lineage,
                team_controller_role_id=controller, team_escalated_to_coordinator=escalated,
            )
            _notify_watch_job(self.server, job, 'created')
            self._schedule_changed()
            self.send_json(201, {'job': _public_job(self.server, job), 'next_runs': _job_preview(job), **result})

    def post_schedule_preview(self, path, match):
        with self._schedule_errors():
            self.send_json(200, _preview(self._read_schedule_json(_MAX_PREVIEW_BODY)))

    def get_schedule_runs(self, path, match):
        with self._schedule_errors():
            limit = _run_limit(_query(self.path, 'limit'))
            job_id = match.group(1) if isinstance(match, re.Match) else None
            if job_id is not None:
                _job_or_404(job_id)
            self.send_json(200, {'runs': schedule_store.list_runs(job_id, limit=limit)})

    def get_schedule_job(self, path, match):
        with self._schedule_errors():
            params = _query(self.path, 'include_script', 'limit')
            include_script = params.get('include_script', '0')
            if include_script not in ('0', '1'):
                raise schedule_store.ScheduleValidationError('include_script 必须为 0 或 1')
            limit = _run_limit(params)
            job_id = match.group(1)
            job = _job_or_404(job_id, include_script=include_script == '1')
            self.send_json(200, {
                'job': _public_job(self.server, job), 'runs': schedule_store.list_runs(job_id, limit=limit), 'next_runs': _job_preview(job),
            })

    def put_schedule_job(self, path, match):
        with self._schedule_errors():
            job_id, payload = match.group(1), self._read_schedule_json(_MAX_JOB_BODY)
            preflight = _pop_preflight(payload)
            existing = _job_or_404(job_id) if preflight else None
            accepted, result, excerpt, meta = (
                self._schedule_preflight(payload, existing=existing) if preflight else (True, {}, '', None)
            )
            if not accepted:
                return
            job = schedule_store.update_job(job_id, payload, preflight_excerpt=excerpt, preflight_meta=meta,
                                            expected_updated_at=existing['updated_at'] if result else None)
            self._schedule_changed()
            self.send_json(200, {'job': _public_job(self.server, job), 'next_runs': _job_preview(job), **result})

    def post_schedule_action(self, path, match):
        with self._schedule_errors():
            job_id, action = match.groups()
            payload = self._read_schedule_json(4 * 1024 if action in {'redeliver', 'transfer'} else _MAX_ACTION_BODY,
                                               allow_empty=True)
            if action == 'redeliver':
                if (payload.keys() - {'allow_unarchive', 'allow_restore_worktree'}
                        or any(type(value) is not bool for value in payload.values())):
                    raise schedule_store.ScheduleValidationError('重投请求仅接受布尔确认字段')
                result = self.server.scheduler_engine().redeliver_watch_callback(job_id, **payload)
                self._schedule_changed()
                self.send_json(202, {'job': _public_job(self.server, result), 'event': result.get('pending_callback') if isinstance(result, dict) else None})
                return
            elif action == 'transfer':
                if payload.keys() - {'target_session_id', 'new_session', 'host', 'cwd'}:
                    raise schedule_store.ScheduleValidationError('转交请求包含未知字段')
                if 'target_session_id' in payload:
                    if (payload.keys() != {'target_session_id'}
                            or not isinstance(payload['target_session_id'], str)
                            or not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', payload['target_session_id'])):
                        raise schedule_store.ScheduleValidationError('转交仅接受有效目标会话，不能同时新建')
                else:
                    if payload.get('new_session') is not True:
                        raise schedule_store.ScheduleValidationError('转交必须指定目标会话或 new_session:true')
                    if 'host' in payload and payload['host'] not in ('codex', 'claude', 'antigravity'):
                        raise schedule_store.ScheduleValidationError('转交宿主无效')
                    if 'cwd' in payload and (not isinstance(payload['cwd'], str)
                            or not payload['cwd'].startswith('/')
                            or any(ord(c) < 32 or ord(c) == 127 for c in payload['cwd'])):
                        raise schedule_store.ScheduleValidationError('转交目录必须是绝对路径')
                result = self.server.scheduler_engine().transfer_watch_callback(job_id, **payload)
                self._schedule_changed()
                self.send_json(202, {'job': _public_job(self.server, result), 'event': result.get('pending_callback') if isinstance(result, dict) else None})
                return
            elif action == 'pause':
                reason = payload.get('reason')
                if payload.keys() - {'reason'} or (reason is not None and not isinstance(reason, str)):
                    raise schedule_store.ScheduleValidationError('暂停请求仅接受文本 reason')
                job = schedule_store.pause_job(job_id, reason=reason)
                body = {'job': _public_job(self.server, job)}
            elif action == 'extend':
                if payload.keys() - {'extend_seconds', 'extend_wakeups'}:
                    raise schedule_store.ScheduleValidationError('续期请求仅接受 extend_seconds 和 extend_wakeups')
                job = schedule_store.extend_watch(job_id, **payload)
                keys = ('job_id', 'status', 'expires_at', 'chain_expires_at',
                        'max_wakeups', 'remaining_wakeups', 'stalled_wakeups')
                body = {'job': _public_job(self.server, job), 'next_runs': _job_preview(job), 'extended': {key: job[key] for key in keys}}
            elif payload:
                raise schedule_store.ScheduleValidationError('此操作仅接受空请求体或 {}')
            elif action == 'delete':
                job = _job_or_404(job_id)
                if not schedule_store.delete_job(job_id):
                    raise schedule_store.ScheduleValidationError('定时任务不存在', status=404)
                body = {'ok': True, 'deleted': True, 'job_id': job_id}
            elif action == 'resume':
                job = schedule_store.resume_job(job_id)
                body = {'job': _public_job(self.server, job), 'next_runs': _job_preview(job)}
            else:
                run = self.server.scheduler_engine().trigger_now(job_id)
                self.server.bump_event_seq()
                self.send_json(202, {'run': run, 'job': _public_job(self.server, _job_or_404(job_id))})
                return
            if action in {'pause', 'delete'}:
                engine = self.server.scheduler_engine()
                engine.cancel_pending_job_runs(job_id)
                # Store pause/delete already cancel durable events; also stop in-flight delivery.
                cancel = getattr(engine, 'cancel_job_callbacks', None)
                if callable(cancel):
                    cancel(job_id)
            if action == 'delete':
                _notify_watch_job(self.server, job, 'deleted', status='deleted')
            elif action in {'pause', 'resume', 'extend'}:
                _notify_watch_job(self.server, job, {'pause': 'paused', 'resume': 'resumed',
                                                    'extend': 'extended'}[action])
            self._schedule_changed()
            self.send_json(200, body)

    def post_schedule_cancel_run(self, path, match):
        with self._schedule_errors():
            if self._read_schedule_json(_MAX_ACTION_BODY, allow_empty=True):
                raise schedule_store.ScheduleValidationError('取消运行仅接受空请求体或 {}')
            run = self.server.scheduler_engine().cancel_run(match.group(1))
            if run.get('status') in {'running', 'canceled'} and run.get('job_id'):
                # Canceling a run leaves the watch's schedule intact.
                _notify_watch_job(self.server, schedule_store.get_job(run['job_id']), 'run_canceled')
            self.server.bump_event_seq()
            self.send_json(200, {'run': run})
