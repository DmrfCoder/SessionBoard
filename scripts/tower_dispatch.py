#!/usr/bin/env python3
"""Dispatch a Tower session, inheriting its source channel on the local server."""
import argparse
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import stat
import sys
import uuid

DEFAULT_DATA_DIR = '.codex/session-board-ui'
DATA_DIR_ENV = ('TOWER_DATA_DIR', 'TATAI_DATA_DIR', 'BOARD_DATA_DIR')
PORT_ENV = ('TOWER_PORT', 'TATAI_PORT', 'BOARD_PORT')
SOURCE_ENV = ('TOWER_TEAM_ROOT_SESSION', 'TOWER_SESSION_ID', 'SESSION_BOARD_ROOT_SESSION', 'TOWER_ROOT_SESSION')
ROLE_ENV = ('TOWER_TEAM_ROLE_ID', 'TOWER_TEAM_ROLE_MENTION')


class DispatchError(Exception):
    pass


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


def read_port(explicit=None):
    value = explicit if explicit is not None else next((os.environ[k] for k in PORT_ENV if os.environ.get(k)), '50544')
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise DispatchError('端口必须为 1–65535') from exc
    if not 1 <= port <= 65535:
        raise DispatchError('端口必须为 1–65535')
    return port


def request(port, payload, directories):
    rejected = None
    for directory in directories:
        token = read_token(directory)
        if not token:
            continue
        headers = {'X-Board-Token': token, 'Content-Type': 'application/json'}
        for field, header in (('source_session_id', 'X-Tower-Source-Session'),
                              ('source_role_id', 'X-Tower-Source-Role'), ('caller', 'X-Tower-Caller')):
            if payload.get(field):
                # HTTP headers are Latin-1; UTF-8 labels remain lossless in JSON.
                try:
                    str(payload[field]).encode('latin-1')
                except UnicodeError:
                    continue
                headers[header] = str(payload[field])
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        try:
            # Deliberately no URL opener, proxy, redirect or Origin. Token stays on loopback.
            with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=60)) as conn:
                conn.request('POST', '/api/threads', body=body, headers=headers)
                with closing(conn.getresponse()) as response:
                    status, raw = response.status, response.read(2 * 1024 * 1024 + 1)
        except (OSError, http.client.HTTPException) as exc:
            # Never retry an uncertain create: doing so could duplicate external work.
            raise DispatchError('无法连接 Tower 本机服务或响应中断，请核对是否已创建会话') from exc
        if status in (401, 403):
            rejected = status
            continue
        if len(raw) > 2 * 1024 * 1024:
            raise DispatchError('Tower 响应过大')
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise DispatchError('Tower 返回无效 JSON（HTTP %s）' % status) from exc
        if not 200 <= status < 300:
            reason = str(data.get('error') or data.get('message') or '')[:300] if isinstance(data, dict) else ''
            raise DispatchError('Tower 返回 HTTP %s：%s' % (status, reason))
        if not isinstance(data, dict) or not data.get('threadId'):
            raise DispatchError('Tower 未返回有效的新会话标识')
        return data
    if rejected:
        raise DispatchError('Tower 拒绝了本机令牌（HTTP %s）' % rejected)
    raise DispatchError('未找到有效的 0600 本机 token 文件')


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument('--folder')
    target.add_argument('--project-id')
    target.add_argument('--chat', action='store_true')
    prompt = p.add_mutually_exclusive_group(required=True)
    prompt.add_argument('--prompt', help='任务文本，- 表示从 stdin 读取')
    prompt.add_argument('--prompt-file')
    p.add_argument('--worktree-mode', choices=('auto', 'direct', 'worktree', 'wait_main', 'readonly_main'), default='auto')
    p.add_argument('--source-session')
    p.add_argument('--source-role')
    p.add_argument('--caller')
    for option in ('host', 'model', 'effort', 'preset-id', 'data-dir'):
        p.add_argument('--' + option)
    p.add_argument('--port', type=int)
    p.add_argument('--json', action='store_true')
    return p


def command_payload(args):
    text = Path(args.prompt_file).read_text(encoding='utf-8') if args.prompt_file else (
        sys.stdin.read() if args.prompt == '-' else args.prompt)
    if not text or not text.strip():
        raise DispatchError('任务文本不能为空')
    payload = {'prompt': text, 'worktree_mode': args.worktree_mode}
    if args.folder:
        payload['folderPath'] = str(Path(args.folder).expanduser().resolve())
    elif args.project_id:
        payload['projectId'] = args.project_id
    else:
        payload['chat'] = True
    source = args.source_session if args.source_session is not None else next((os.environ[k] for k in SOURCE_ENV if os.environ.get(k)), None)
    role = args.source_role if args.source_role is not None else next((os.environ[k] for k in ROLE_ENV if os.environ.get(k)), None)
    if source:
        try:
            uuid.UUID(source)
        except (ValueError, TypeError, AttributeError) as exc:
            raise DispatchError('来源会话必须是合法 UUID') from exc
        payload['source_session_id'] = source
    for field, value in (('source_role_id', role), ('caller', args.caller), ('host', args.host),
                         ('model', args.model), ('effort', args.effort), ('presetId', args.preset_id)):
        if value:
            if any(c in str(value) for c in ('\r', '\n')) and field in ('source_role_id', 'caller'):
                raise DispatchError('来源角色与调用方不能含换行')
            payload[field] = value
    return payload


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        data = request(read_port(args.port), command_payload(args), data_directories(args.data_dir))
        if args.json:
            print(json.dumps(data, ensure_ascii=False))
        else:
            source = data.get('dispatch_source') or {}
            print('threadId=%s hostId=%s channel_resolution=%s' % (
                data['threadId'], data.get('hostId') or '', source.get('channel_resolution') or ''))
        return 0
    except (DispatchError, OSError, ValueError, TypeError) as exc:
        print('tower-dispatch: ' + str(exc)[:900], file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
