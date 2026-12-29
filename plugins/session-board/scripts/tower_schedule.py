#!/usr/bin/env python3
"""Manage native Tower schedules through the authenticated loopback API only."""
import argparse
from contextlib import closing
import http.client
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from urllib.parse import urlencode

DEFAULT_DATA_DIR = '.codex/session-board-ui'
DATA_DIR_ENV = ('TOWER_DATA_DIR', 'TATAI_DATA_DIR', 'BOARD_DATA_DIR')
PORT_ENV = ('TOWER_PORT', 'TATAI_PORT', 'BOARD_PORT')
JOB_ID = re.compile(r'^sched_[0-9a-f]{12}$')


class ScheduleError(Exception):
    pass


def duration(value):
    match = re.fullmatch(r'(\d+)([smhd]?)', str(value))
    if not match:
        raise argparse.ArgumentTypeError('时长须为整数秒或 30s/10m/2h/1d')
    seconds = int(match[1]) * {'': 1, 's': 1, 'm': 60, 'h': 3600, 'd': 86400}[match[2]]
    if seconds <= 0 or seconds > 3153600000:
        raise argparse.ArgumentTypeError('时长超出允许范围')
    return seconds


def backoff_durations(value):
    intervals = [duration(part.strip()) for part in value.split(',')]
    if not 1 <= len(intervals) <= 8 or any(not 30 <= item <= 3600 for item in intervals):
        raise argparse.ArgumentTypeError('backoff 须为 1–8 个时长，每项 30–3600 秒')
    return intervals


def data_directories(explicit=None):
    home = Path.home()
    candidates = [explicit, *(os.environ.get(key) for key in DATA_DIR_ENV)]
    if sys.platform.startswith('linux'):
        xdg_data = os.environ.get('XDG_DATA_HOME')
        candidates.append(home / '.tower-devbox')
        if xdg_data:
            candidates.append(Path(xdg_data) / 'tower')
        candidates.extend(home / rel for rel in (
            '.local/share/tower', DEFAULT_DATA_DIR, '.codex/session-board-ui',
            'Library/Application Support/Tower', 'Library/Application Support/Tatai',
        ))
    else:
        candidates.extend(home / rel for rel in (
            DEFAULT_DATA_DIR, 'Library/Application Support/Tower', 'Library/Application Support/Tatai',
            '.codex/session-board-ui',
        ))
    return list(dict.fromkeys(Path(p).expanduser().resolve() for p in candidates if p))


def read_token(directory):
    try:
        fd = os.open(str(directory / 'token'), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
            return None
        raw = handle.read(1025)
    try:
        token = raw.decode('ascii').strip()
    except UnicodeError:
        return None
    return token if token and len(raw) <= 1024 and all(33 <= ord(c) <= 126 for c in token) else None


def request(port, method, path, payload, directories):
    rejected = None
    for directory in directories:
        token = read_token(directory)
        if not token:
            continue
        headers = {'X-Board-Token': token}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        # No URL opener, proxy, redirect or Origin: the token never leaves loopback.
        try:
            with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=60 if isinstance(payload, dict) and payload.get('preflight') else 15)) as conn:
                conn.request(method, path, body=body, headers=headers)
                with closing(conn.getresponse()) as response:
                    status, raw = response.status, response.read(2 * 1024 * 1024 + 1)
        except (OSError, http.client.HTTPException) as exc:
            raise ScheduleError('无法连接 Tower 本机服务，请确认 Tower 正在运行') from exc
        if status in (401, 403):
            rejected = status
            continue
        if len(raw) > 2 * 1024 * 1024:
            raise ScheduleError('Tower 响应过大')
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise ScheduleError('Tower 返回无效 JSON（HTTP %s）' % status) from exc
        if not 200 <= status < 300:
            reason = str(data.get('error') or '')[:200] if isinstance(data, dict) else ''
            preflight = data.get('preflight') if isinstance(data, dict) else None
            if isinstance(preflight, dict):
                details = ['preflight=%s' % preflight.get('outcome', 'unknown')]
                if preflight.get('exit_code') is not None:
                    details.append('exit_code=%s' % preflight['exit_code'])
                for key in ('verdict', 'state_key', 'reason', 'stderr_tail', 'stdout_tail'):
                    value = str(preflight.get(key) or '').strip()
                    if value:
                        details.append('%s=%s' % (key, value[:180]))
                reason += ' · ' + ' · '.join(details)
            raise ScheduleError('Tower 返回 HTTP %s：%s' % (status, reason))
        if not isinstance(data, dict):
            raise ScheduleError('Tower 返回无效记录')
        return data
    if rejected:
        raise ScheduleError('Tower 拒绝了本机令牌（HTTP %s）' % rejected)
    raise ScheduleError('未找到有效的 0600 本机 token 文件')


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--data-dir')
    common.add_argument('--port', type=int)
    common.add_argument('--format', choices=('text', 'json'), default='text')
    p = argparse.ArgumentParser(description=__doc__, parents=[common])
    subs = p.add_subparsers(dest='command', required=True)
    for name in ('create', 'watch', 'list', 'get', 'update', 'pause', 'resume', 'delete', 'run-now', 'runs', 'preview', 'extend', 'redeliver', 'transfer'):
        sub = subs.add_parser(name)
        for action in common._actions:
            if action.dest != 'help':
                kwargs = {'default': argparse.SUPPRESS}
                if action.type: kwargs['type'] = action.type
                if action.choices: kwargs['choices'] = action.choices
                sub.add_argument(*action.option_strings, **kwargs)
        if name in ('get', 'update', 'pause', 'resume', 'delete', 'run-now', 'extend', 'redeliver', 'transfer'):
            sub.add_argument('job_id')
        if name == 'redeliver':
            sub.add_argument('--allow-unarchive', action='store_true')
            sub.add_argument('--allow-restore-worktree', action='store_true')
        if name == 'transfer':
            destination = sub.add_mutually_exclusive_group(required=True)
            destination.add_argument('--target-session-id')
            destination.add_argument('--new-session', action='store_true')
            sub.add_argument('--host')
            sub.add_argument('--cwd')
        if name == 'extend':
            sub.add_argument('--by', type=duration, default=14400)
            sub.add_argument('--add-wakeups', type=int, default=6)
        if name == 'runs': sub.add_argument('job_id', nargs='?')
        if name in ('list',):
            sub.add_argument('--session-id')
            sub.add_argument('--status')
            sub.add_argument('--job-kind', choices=('schedule', 'async_watch'))
            sub.add_argument('--root-run-id')
        if name in ('get', 'runs'):
            sub.add_argument('--limit', type=int, default=50)
        if name == 'get': sub.add_argument('--include-script', action='store_true')
        if name == 'pause': sub.add_argument('--reason')
        if name in ('create', 'watch', 'update', 'preview'):
            source = sub.add_mutually_exclusive_group()
            source.add_argument('--json', dest='json_text')
            source.add_argument('--json-file')
            timing = sub.add_mutually_exclusive_group()
            timing.add_argument('--at')
            timing.add_argument('--in', dest='delay', type=duration)
            timing.add_argument('--cron')
            timing.add_argument('--every', type=duration)
            sub.add_argument('--timezone')
            if name == 'preview': sub.add_argument('--count', type=int)
            else:
                sub.add_argument('--name')
                sub.add_argument('--target-kind', choices=('session_followup', 'new_session', 'script_check', 'session_watch'))
                for option in ('session-id', 'prompt', 'host', 'cwd', 'model', 'effort', 'team-id', 'script-type', 'condition', 'pattern'):
                    sub.add_argument('--' + option, **({'help': '外部等待默认使用无脚本定时守望；可选脚本观测 observe，或本地确定性检查 exit_zero'} if option == 'condition' else {}))
                sub.add_argument('--script-file')
                sub.add_argument('--timeout-seconds', type=int)
                sub.add_argument('--spawn-depth', type=int)
                sub.add_argument('--created-by-session-id')
                sub.add_argument('--notify-policy', choices=('always', 'on_trigger', 'on_error', 'never'))
                sub.add_argument('--overlap-policy', choices=('queue', 'skip', 'cancel_prev'))
                sub.add_argument('--misfire-policy', choices=('run_once', 'run_latest', 'skip'))
                if name == 'watch':
                    sub.add_argument('--backoff', type=backoff_durations, help='渐进巡检间隔，如 3m,5m,10m（最后一项封顶）')
                    sub.add_argument('--no-preflight', action='store_true')
                    sub.add_argument('--watch-session')
                    sub.add_argument('--delivery-job-id')
                    sub.add_argument('--settle-seconds', type=int)
                    sub.add_argument('--no-wait-deploy', action='store_true')
                    sub.add_argument('--no-wait-watches', action='store_true')
                    for option in ('summary', 'external-ids', 'stage', 'artifact-paths', 'next-action', 'dedupe-key', 'root-run-id'):
                        sub.add_argument('--' + option)
                    sub.add_argument('--ttl', type=duration)
                    sub.add_argument('--chain-ttl', type=duration)
                    sub.add_argument('--max-wakeups', type=int)
    return p


def payload_for(args):
    data = {}
    if args.json_text is not None or args.json_file is not None:
        raw = args.json_text if args.json_text is not None else Path(args.json_file).read_text(encoding='utf-8')
        data = json.loads(raw, parse_constant=lambda x: (_ for _ in ()).throw(ValueError('非有限 JSON 数值')))
        if not isinstance(data, dict): raise ScheduleError('JSON 必须为对象')
    for attr, field in (('at', 'run_at'), ('delay', 'delay_seconds'), ('cron', 'cron_expr'), ('every', 'interval_seconds')):
        value = getattr(args, attr, None)
        if value is not None:
            data.update(schedule_kind={'at': 'once', 'delay': 'once', 'cron': 'cron', 'every': 'interval'}[attr])
            for key in ('run_at', 'delay_seconds', 'cron_expr', 'interval_seconds'): data.pop(key, None)
            data[field] = value
    for key in ('name', 'timezone', 'target_kind', 'notify_policy', 'overlap_policy', 'misfire_policy', 'created_by_session_id', 'count'):
        if getattr(args, key, None) is not None: data[key] = getattr(args, key)
    if args.command != 'preview':
        if 'target_config' in data and not isinstance(data['target_config'], dict):
            raise ScheduleError('target_config 必须为对象')
        config = dict(data.get('target_config') or {})
        for key in ('session_id', 'prompt', 'host', 'cwd', 'model', 'effort', 'team_id', 'script_type', 'condition', 'pattern', 'timeout_seconds'):
            if getattr(args, key, None) is not None: config[key] = getattr(args, key)
        if config: data['target_config'] = config
        if args.script_file: data['script_content'] = Path(args.script_file).read_text(encoding='utf-8')
        if args.spawn_depth is not None: data['spawn_depth'] = args.spawn_depth
        if 'spawn_depth' in data and (isinstance(data['spawn_depth'], bool) or not isinstance(data['spawn_depth'], int) or data['spawn_depth'] < 0):
            raise ScheduleError('spawn_depth 必须为非负整数')
        inherited = os.environ.get('TOWER_SCHEDULE_SPAWN_DEPTH')
        if inherited is not None:
            depth = int(inherited)
            if depth < 0: raise ScheduleError('spawn_depth 不可为负数')
            data['spawn_depth'] = max(depth, int(data.get('spawn_depth', 0)))
    return watch_payload(args, data) if args.command == 'watch' else data


def watch_payload(args, data):
    """Normalize a bounded watch while preserving explicit JSON settings."""
    data['job_kind'] = 'async_watch'
    for attr, field, default in (('ttl', 'ttl_seconds', 14400),):
        value = getattr(args, attr)
        if value is not None:
            data[field] = value
        else:
            data.setdefault(field, default)
    if type(data['ttl_seconds']) is not int or not 60 <= data['ttl_seconds'] <= 86400:
        raise ScheduleError('ttl_seconds 必须为 60–86400 秒')
    if args.chain_ttl is not None:
        data['chain_ttl_seconds'] = args.chain_ttl
    else:
        data.setdefault('chain_ttl_seconds', max(28800, data['ttl_seconds']))
    if type(data['chain_ttl_seconds']) is not int or not 60 <= data['chain_ttl_seconds'] <= 86400:
        raise ScheduleError('chain_ttl_seconds 必须为 60–86400 秒')
    meta = data.get('watch_meta', {})
    if not isinstance(meta, dict): raise ScheduleError('watch_meta 必须为对象')
    meta = dict(meta)
    for key in ('summary', 'external_ids', 'stage', 'artifact_paths', 'next_action'):
        value = getattr(args, key)
        if value is not None:
            meta[key] = list(dict.fromkeys(part.strip() for part in value.split(',') if part.strip())) if key in ('external_ids', 'artifact_paths') else value
    for env, key in (('TOWER_SCHEDULE_JOB_ID', 'parent_job_id'), ('TOWER_SCHEDULE_RUN_ID', 'parent_run_id')):
        if os.environ.get(env): meta[key] = os.environ[env]
    data['watch_meta'] = meta
    for key in ('dedupe_key', 'root_run_id'):
        if getattr(args, key) is not None: data[key] = getattr(args, key)
    if os.environ.get('TOWER_SCHEDULE_ROOT_RUN_ID'):
        data['root_run_id'] = os.environ['TOWER_SCHEDULE_ROOT_RUN_ID']
    config = dict(data.get('target_config') or {})
    session_watch = bool(args.watch_session or config.get('watch_session_id') or data.get('target_kind') == 'session_watch')
    predicate = bool(args.script_file or args.script_type or config.get('script_type') or 'script_content' in data or data.get('target_kind') == 'script_check')
    once = data.get('schedule_kind') == 'once' or 'run_at' in data or 'delay_seconds' in data
    periodic = not session_watch and not predicate and not once
    if args.backoff is not None:
        if not periodic:
            raise ScheduleError('--backoff 仅支持周期定时守望')
        meta['backoff_intervals'] = args.backoff
    if 'backoff_intervals' in meta:
        intervals = meta['backoff_intervals']
        if (not isinstance(intervals, list) or not 1 <= len(intervals) <= 8
                or any(type(item) is not int or not 30 <= item <= 3600 for item in intervals)):
            raise ScheduleError('backoff_intervals 须为 1–8 个整数，每项 30–3600 秒')
    if args.max_wakeups is not None:
        data['max_wakeups'] = args.max_wakeups
    else:
        data.setdefault('max_wakeups', 24 if periodic else 8)
    max_wakeups = 48 if periodic else 20
    if type(data['max_wakeups']) is not int or not 1 <= data['max_wakeups'] <= max_wakeups:
        raise ScheduleError('max_wakeups 必须为 1–%s' % max_wakeups)
    if session_watch and predicate:
        raise ScheduleError('会话守望（--watch-session）与脚本条件守望不可同时使用')
    if session_watch:
        if args.no_preflight:
            data['preflight'] = False
        else:
            data.setdefault('preflight', True)
        if data.get('schedule_kind') not in (None, 'interval'):
            raise ScheduleError('会话守望仅支持 --every 周期检查')
        if data.get('target_kind') not in (None, 'session_watch'):
            raise ScheduleError('会话守望目标必须为 session_watch')
        data.update(target_kind='session_watch', schedule_kind='interval')
        data.setdefault('interval_seconds', 30)
        if args.watch_session:
            config['watch_session_id'] = args.watch_session
        if args.delivery_job_id:
            config['delivery_job_id'] = args.delivery_job_id
        if args.settle_seconds is not None:
            config['settle_seconds'] = args.settle_seconds
        if args.no_wait_deploy:
            config['wait_for_deploy'] = False
        if args.no_wait_watches:
            config['wait_for_watches'] = False
        if not isinstance(config.get('watch_session_id'), str) or not config['watch_session_id'].strip():
            raise ScheduleError('会话守望须提供目标会话 --watch-session')
        ids = list(meta.get('external_ids') or ())
        for extra in (config['watch_session_id'].strip(), (config.get('delivery_job_id') or '').strip()):
            if extra and extra not in ids:
                ids.append(extra)
        meta['external_ids'] = ids
        escalate = config.get('escalate_target', {})
        if not isinstance(escalate, dict) or not isinstance(escalate.get('target_config', {}), dict):
            raise ScheduleError('escalate_target 必须为对象且包含对象 target_config')
        if escalate.get('target_kind') not in (None, 'session_followup'):
            raise ScheduleError('守望只能唤醒原会话')
        target = dict(escalate.get('target_config') or {})
        for key in ('session_id', 'prompt'):
            if key in config: target[key] = config.pop(key)
        config['escalate_target'] = {'target_kind': 'session_followup', 'target_config': target}
    elif predicate:
        if args.no_preflight:
            data['preflight'] = False
        else:
            data.setdefault('preflight', True)
        if data.get('schedule_kind') not in (None, 'interval'):
            raise ScheduleError('条件守望仅支持 --every 周期检查')
        if data.get('target_kind') not in (None, 'script_check'):
            raise ScheduleError('条件守望目标必须为 script_check')
        data.update(target_kind='script_check', schedule_kind='interval')
        data.setdefault('interval_seconds', 120)
        if args.script_file and not config.get('script_type'):
            config['script_type'] = 'py' if Path(args.script_file).suffix == '.py' else 'sh'
        config.setdefault('condition', 'exit_zero')
        escalate = config.get('escalate_target', {})
        if not isinstance(escalate, dict) or not isinstance(escalate.get('target_config', {}), dict):
            raise ScheduleError('escalate_target 必须为对象且包含对象 target_config')
        if escalate.get('target_kind') not in (None, 'session_followup'):
            raise ScheduleError('守望只能唤醒原会话')
        target = dict(escalate.get('target_config') or {})
        for key in ('session_id', 'prompt'):
            if key in config: target[key] = config.pop(key)
        config['escalate_target'] = {'target_kind': 'session_followup', 'target_config': target}
    else:
        if data.get('target_kind') not in (None, 'session_followup') or data.get('schedule_kind') not in (None, 'once', 'interval'):
            raise ScheduleError('定时守望仅支持周期或 --in / --at 接力，且仅可唤醒原会话')
        data['target_kind'] = 'session_followup'
        if periodic:
            data['schedule_kind'] = 'interval'
            if 'interval_seconds' not in data:
                if 'backoff_intervals' not in meta:
                    meta['backoff_intervals'] = [180, 300, 600]
                data['interval_seconds'] = meta['backoff_intervals'][0]
        else:
            data['schedule_kind'] = 'once'
        target = config
    if not isinstance(target.get('session_id'), str) or not target['session_id'].strip() or not isinstance(target.get('prompt'), str) or not target['prompt'].strip():
        raise ScheduleError('守望须提供原会话 session_id 与续跑 prompt')
    data['target_config'] = config
    return data


def command_request(args):
    cmd, job = args.command, getattr(args, 'job_id', None)
    if job and not JOB_ID.fullmatch(job): raise ScheduleError('无效的定时任务 ID')
    base = '/api/schedules'
    if cmd in ('create', 'watch', 'update', 'preview'):
        return ('PUT' if cmd == 'update' else 'POST', base + ('/' + job if cmd == 'update' else '/preview' if cmd == 'preview' else ''), payload_for(args))
    if cmd == 'redeliver':
        return 'POST', base + '/' + job + '/redeliver', {
            'allow_unarchive': args.allow_unarchive,
            'allow_restore_worktree': args.allow_restore_worktree}
    if cmd == 'transfer':
        if not args.new_session and (args.host or args.cwd):
            raise ScheduleError('--host / --cwd 仅用于 --new-session')
        if args.new_session:
            data = {'new_session': True}
            data.update({key: getattr(args, key) for key in ('host', 'cwd') if getattr(args, key)})
        else:
            if not args.target_session_id.strip():
                raise ScheduleError('须提供目标会话 ID')
            data = {'target_session_id': args.target_session_id}
        return 'POST', base + '/' + job + '/transfer', data
    if cmd == 'extend':
        if not 300 <= args.by <= 86400:
            raise ScheduleError('extend_seconds 必须为 300–86400 秒')
        if not 0 <= args.add_wakeups <= 20:
            raise ScheduleError('extend_wakeups 必须为 0–20')
        return 'POST', base + '/' + job + '/extend', {
            'extend_seconds': args.by, 'extend_wakeups': args.add_wakeups}
    if cmd in ('pause', 'resume', 'delete', 'run-now'):
        return 'POST', base + '/' + job + '/' + cmd, {'reason': args.reason} if cmd == 'pause' and args.reason else {}
    query = {}
    if cmd == 'list':
        query = {key: getattr(args, key) for key in ('session_id', 'status', 'job_kind', 'root_run_id') if getattr(args, key)}
        path = base
    elif cmd == 'get':
        path = base + '/' + job
        query = {'limit': args.limit, 'include_script': int(args.include_script)}
    else:
        path = base + ('/' + job if job else '') + '/runs'
        query = {'limit': args.limit}
    return 'GET', path + ('?' + urlencode(query) if query else ''), None


def text_result(data):
    rows = next((data[key] for key in ('jobs', 'runs', 'next_runs') if key in data), None)
    if rows is not None:
        return '\n'.join(text_result({'job': x}) for x in rows) or '暂无记录'
    item = data.get('job') or data.get('run')
    if isinstance(item, dict):
        return ' · '.join('%s=%s' % (key, item[key]) for key in ('job_id', 'run_id', 'name', 'status', 'root_run_id', 'next_run_at', 'expires_at', 'chain_expires_at', 'scheduled_for', 'local_iso') if key in item)
    return json.dumps(data, ensure_ascii=False)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        port = args.port if args.port is not None else int(next((os.environ[k] for k in PORT_ENV if os.environ.get(k)), '50544'))
        if not 1 <= port <= 65535: raise ScheduleError('端口必须为 1–65535')
        method, path, payload = command_request(args)
        data = request(port, method, path, payload, data_directories(args.data_dir))
        if args.command in ('create', 'watch'):
            job = data.get('job') or {}
            times = ('next_run_at', 'expires_at') if args.command == 'watch' else ('next_run_at',)
            if not isinstance(job, dict) or not JOB_ID.fullmatch(str(job.get('job_id') or '')) or any(type(job.get(key)) not in (int, float) or not math.isfinite(job[key]) for key in times):
                fields = 'job_id、next_run_at 与 expires_at' if args.command == 'watch' else 'job_id 与下次触发时间'
                raise ScheduleError('任务注册未获有效 %s，不可宣称创建成功' % fields)
        print(json.dumps(data, ensure_ascii=False) if args.format == 'json' else text_result(data))
        return 0
    except (ScheduleError, OSError, ValueError, TypeError) as exc:
        print('tower-schedule: ' + str(exc)[:900], file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
