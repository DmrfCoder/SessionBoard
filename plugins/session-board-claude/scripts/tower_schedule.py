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


def data_directories(explicit=None):
    candidates = [explicit, *(os.environ.get(key) for key in DATA_DIR_ENV)]
    candidates.extend(Path.home() / rel for rel in (DEFAULT_DATA_DIR,
                      'Library/Application Support/Tower', 'Library/Application Support/Tatai',
                      '.codex/session-board-ui'))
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
            with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=15)) as conn:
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
    for name in ('create', 'list', 'get', 'update', 'pause', 'resume', 'delete', 'run-now', 'runs', 'preview'):
        sub = subs.add_parser(name)
        for action in common._actions:
            if action.dest != 'help':
                kwargs = {'default': argparse.SUPPRESS}
                if action.type: kwargs['type'] = action.type
                if action.choices: kwargs['choices'] = action.choices
                sub.add_argument(*action.option_strings, **kwargs)
        if name in ('get', 'update', 'pause', 'resume', 'delete', 'run-now'):
            sub.add_argument('job_id')
        if name == 'runs': sub.add_argument('job_id', nargs='?')
        if name in ('list',):
            sub.add_argument('--session-id')
            sub.add_argument('--status')
        if name in ('get', 'runs'):
            sub.add_argument('--limit', type=int, default=50)
        if name == 'get': sub.add_argument('--include-script', action='store_true')
        if name == 'pause': sub.add_argument('--reason')
        if name in ('create', 'update', 'preview'):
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
                sub.add_argument('--target-kind', choices=('session_followup', 'new_session', 'script_check'))
                for option in ('session-id', 'prompt', 'host', 'cwd', 'model', 'effort', 'team-id', 'script-type', 'condition', 'pattern'):
                    sub.add_argument('--' + option)
                sub.add_argument('--script-file')
                sub.add_argument('--timeout-seconds', type=int)
                sub.add_argument('--spawn-depth', type=int)
                sub.add_argument('--created-by-session-id')
                sub.add_argument('--notify-policy', choices=('always', 'on_trigger', 'on_error', 'never'))
                sub.add_argument('--overlap-policy', choices=('queue', 'skip', 'cancel_prev'))
                sub.add_argument('--misfire-policy', choices=('run_once', 'run_latest', 'skip'))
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
    return data


def command_request(args):
    cmd, job = args.command, getattr(args, 'job_id', None)
    if job and not JOB_ID.fullmatch(job): raise ScheduleError('无效的定时任务 ID')
    base = '/api/schedules'
    if cmd in ('create', 'update', 'preview'):
        return ('PUT' if cmd == 'update' else 'POST', base + ('/' + job if cmd == 'update' else '/preview' if cmd == 'preview' else ''), payload_for(args))
    if cmd in ('pause', 'resume', 'delete', 'run-now'):
        return 'POST', base + '/' + job + '/' + cmd, {'reason': args.reason} if cmd == 'pause' and args.reason else {}
    query = {}
    if cmd == 'list':
        query = {key: getattr(args, key) for key in ('session_id', 'status') if getattr(args, key)}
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
        return ' · '.join('%s=%s' % (key, item[key]) for key in ('job_id', 'run_id', 'name', 'status', 'next_run_at', 'scheduled_for', 'local_iso') if key in item)
    return json.dumps(data, ensure_ascii=False)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        port = args.port if args.port is not None else int(next((os.environ[k] for k in PORT_ENV if os.environ.get(k)), '50544'))
        if not 1 <= port <= 65535: raise ScheduleError('端口必须为 1–65535')
        method, path, payload = command_request(args)
        data = request(port, method, path, payload, data_directories(args.data_dir))
        if args.command == 'create':
            job = data.get('job') or {}
            if not JOB_ID.fullmatch(str(job.get('job_id') or '')) or isinstance(job.get('next_run_at'), bool) or not isinstance(job.get('next_run_at'), (int, float)) or not math.isfinite(job['next_run_at']):
                raise ScheduleError('任务注册未获有效 job_id 与下次触发时间，不可宣称创建成功')
        print(json.dumps(data, ensure_ascii=False) if args.format == 'json' else text_result(data))
        return 0
    except (ScheduleError, OSError, ValueError, TypeError) as exc:
        print('tower-schedule: ' + str(exc)[:300], file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
