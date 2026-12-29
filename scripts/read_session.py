#!/usr/bin/env python3
"""Read a Tower transcript through the local API or the persisted team ledger."""
import argparse
from contextlib import closing
from datetime import datetime
import errno
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import stat
import sys
from urllib.parse import urlencode, urlsplit
from uuid import UUID

DEFAULT_DATA_DIR = '.codex/session-board-ui'
DATA_DIR_ENV = ('TOWER_DATA_DIR', 'TATAI_DATA_DIR', 'BOARD_DATA_DIR')
PORT_ENV = ('TOWER_PORT', 'TATAI_PORT', 'BOARD_PORT')
TEAM_CARDS = {'handoff', 'checkpoint', 'plan', 'gate', 'mode_divider', 'user_confirmation'}
MODE_LABELS = {'single': '单 Agent', 'multi': '多 Agent', 'single_to_multi': '单转多 Agent'}
NODE_ALIAS_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
DIRECT_NODES_FILENAME = 'direct-nodes.json'


class ReadError(Exception):
    """The requested records could not be read."""


def concise_messages(messages, *, running=False):
    """Keep the conversation, team cards, question calls and the last live process group."""
    groups = []
    offline_conflict = False
    for message in messages:
        if message.get('worktree_conflict_child'):
            continue
        team = message.get('team_meta') or {}
        # The offline reader and older local servers can return unannotated ledger entries.
        if message.get('kind') == 'system_trigger':
            offline_conflict = False
        elif (message.get('role') == 'user' and not message.get('worktree_deploy_child')
                and message.get('kind') != 'user_confirmation' and team.get('kind') != 'user_confirmation'):
            offline_conflict = (
                team.get('internal_worktree_task') == 'resolve_conflict'
                or message.get('internal_worktree_task') == 'resolve_conflict'
                or str(message.get('request_id') or team.get('request_id') or '').startswith('worktree_conflict_')
                or (message.get('text') or '').lstrip().startswith('【Tower 内部任务】解冲突并复测')
            )
        if offline_conflict:
            continue
        phase = message.get('phase')
        has_body = (message.get('text') or '').strip() or message.get('images') or message.get('inline_images')
        process = (message.get('role') == 'assistant' and phase != 'final_answer'
                   and (phase or not has_body)
                   and team.get('kind') not in TEAM_CARDS)
        source = 'cli' if message.get('reply_source') == 'cli' or message.get('via_cli') else 'app'
        key = (source, team.get('role_id') or '') if process else None
        if groups and groups[-1][0] is not None and (
                message.get('kind') == 'compaction' or key == groups[-1][0]):
            groups[-1][1].append(message)
        else:
            groups.append((key, [message]))
    live = next((items for _, items in reversed(groups) if items[0].get('kind') != 'compaction'), None)
    return [
        message
        for key, items in groups
        for message in items
        if key is None or (running and items is live)
        or (message.get('team_meta') or {}).get('kind') in {'role_live', 'question'}
        or message.get('asks_question') or message.get('kind') in {'question', 'compaction'}
        or any(step.get('kind') == 'question' for step in message.get('tool_steps') or ())
    ]


def session_metadata(session_id, task, state, *, has_history, converted=False,
                     updated_at=None, resolved_from=None):
    """Shared metadata for the local API and the offline reader."""
    meta = {
        'session_id': session_id,
        'native_session_id': task.get('native_session_id'),
        'title': task.get('title'),
        'provider': task.get('provider'),
        'cwd': task.get('cwd'),
        'status': ((task.get('status') if state.get('enabled') is not True else state.get('status'))
                   or task.get('status') or state.get('status') or 'unknown'),
        'team_enabled': has_history and bool(state) and state.get('enabled', True) is True,
        'team_has_history': has_history,
        'team_mode': ('single_to_multi' if converted else 'multi') if has_history else 'single',
        'updated_at': max((x for x in (task.get('updated_at'), updated_at)
                           if isinstance(x, (int, float))), default=None),
        'resolved_from': resolved_from,
    }
    for key in ('group_id', 'group_name', 'topic_key', 'topic_title', 'source_kind', 'summary_one_liner', 'source_url'):
        if task.get(key):
            meta[key] = task[key]
    return meta


def data_directories(explicit):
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
    return list(dict.fromkeys(Path(path).expanduser().resolve() for path in candidates if path))


def http_get(port, path, token=None):
    # A direct connection keeps the board token on loopback and never follows redirects.
    headers = {'X-Board-Token': token} if token else {}
    with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=15)) as conn:
        conn.request('GET', path, headers=headers)
        with closing(conn.getresponse()) as response:
            return response.status, response.read()


def parse_session_target(raw):
    text = str(raw or '').strip()
    if ':' in text:
        node_raw, sid_raw = text.split(':', 1)
        node = node_raw.strip().lower()
        if not NODE_ALIAS_RE.fullmatch(node):
            raise argparse.ArgumentTypeError('节点名仅允许小写字母、数字、连字符和下划线')
        try:
            sid = str(UUID(sid_raw.strip()))
        except ValueError as exc:
            raise argparse.ArgumentTypeError('会话 ID 须为有效的 UUID 或 <node>:<uuid>') from exc
        return node, sid
    try:
        return None, str(UUID(text))
    except ValueError as exc:
        raise argparse.ArgumentTypeError('会话 ID 须为有效的 UUID 或 <node>:<uuid>') from exc


def _read_0600_bytes(path, max_bytes):
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            return None
        if info.st_size > max_bytes:
            return None
        with os.fdopen(fd, 'rb') as handle:
            fd = -1
            return handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)


def _load_direct_node(directories, node):
    for directory in directories:
        raw = _read_0600_bytes(directory / DIRECT_NODES_FILENAME, 256 * 1024)
        if not raw:
            continue
        try:
            parsed = json.loads(raw.decode('utf-8'))
        except (UnicodeError, ValueError):
            continue
        items = parsed['nodes'] if isinstance(parsed, dict) and isinstance(parsed.get('nodes'), list) else (
            parsed if isinstance(parsed, list) else (
                [{'alias': k, **v} for k, v in parsed.items() if isinstance(v, dict)] if isinstance(parsed, dict) else []
            )
        )
        for item in items:
            if not isinstance(item, dict):
                continue
            alias = str(item.get('alias') or '').strip().lower()
            if alias != node:
                continue
            base_url = str(item.get('base_url') or '').strip().rstrip('/')
            parts = urlsplit(base_url)
            if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username is not None:
                continue
            token = None
            token_file = item.get('token_file')
            if isinstance(token_file, str) and token_file.strip():
                tb = _read_0600_bytes(Path(token_file.strip()).expanduser(), 1025)
                if tb:
                    try:
                        token = tb.decode('ascii').strip()
                    except UnicodeError:
                        token = None
            elif isinstance(item.get('token'), str):
                token = item['token'].strip()
            if token and len(token) <= 1024 and all(33 <= ord(c) <= 126 for c in token):
                return {
                    'scheme': parts.scheme, 'host': parts.hostname,
                    'port': parts.port or (443 if parts.scheme == 'https' else 80),
                    'base_path': parts.path.rstrip('/'), 'token': token,
                }
    return None


def read_direct_node(node, session_id, directories, *, final_only, tail, resolve_alias):
    target = _load_direct_node(directories, node)
    if target is None:
        raise ReadError(f'节点 {node} 离线或未配置（peer_offline）')
    params = {'include_meta': 1}
    if final_only:
        params['final_only'] = 1
    if tail is not None:
        params['tail'] = tail
    if resolve_alias:
        params['resolve_alias'] = 1
    path = f"{target['base_path']}/api/sessions/{session_id}/messages?{urlencode(params)}"
    headers = {'X-Board-Token': target['token']}
    try:
        if target['scheme'] == 'https':
            conn = http.client.HTTPSConnection(target['host'], target['port'], timeout=15, context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(target['host'], target['port'], timeout=15)
        with closing(conn):
            conn.request('GET', path, headers=headers)
            with closing(conn.getresponse()) as response:
                status, body = response.status, response.read()
    except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
        raise ReadError(f'节点 {node} 不可达（peer_offline）：{exc}') from exc
    if status == 404:
        raise ReadError(f'节点 {node} 中找不到会话 {session_id}（HTTP 404）')
    if status != 200:
        raise ReadError(f'节点 {node} 消息接口返回 HTTP {status}')
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError) as exc:
        raise ReadError(f'节点 {node} 返回了无效的 JSON') from exc
    if not isinstance(data, dict) or not isinstance(data.get('messages'), list):
        raise ReadError(f'节点 {node} 返回了无效的记录')
    data['node'] = node
    data['namespaced_session_id'] = f'{node}:{session_id}'
    if isinstance(data.get('session_meta'), dict):
        data['session_meta']['node'] = node
        data['session_meta']['namespaced_session_id'] = f'{node}:{session_id}'
    return dict(data, source='direct_node')


def read_online(session_id, directories, port, *, final_only, tail, resolve_alias, node=None):
    params = {'include_meta': 1}
    if final_only:
        params['final_only'] = 1
    if tail is not None:
        params['tail'] = tail
    if resolve_alias:
        params['resolve_alias'] = 1
    if node:
        path = f'/api/nodes/{node}/sessions/{session_id}/messages?{urlencode(params)}'
    else:
        path = f'/api/sessions/{session_id}/messages?{urlencode(params)}'

    rejected = None
    try:
        for directory in directories:
            token_path = directory / 'token'
            if token_path.is_symlink() or not token_path.is_file():
                continue
            try:
                with token_path.open(encoding='ascii') as handle:
                    token = handle.read(1025).strip()
            except (OSError, UnicodeError):
                continue
            if not token or len(token) > 1024 or any(not 33 <= ord(c) <= 126 for c in token):
                continue
            status, body = http_get(port, path, token)
            if status in (401, 403):
                rejected = status
                continue
            if status == 404:
                raise ReadError(f'Tower 中找不到会话 {session_id}（HTTP 404）')
            if status == 503:
                err_info = json_object(body)
                code = err_info.get('error_code') or 'peer_offline'
                reason = err_info.get('reason') or '目标节点离线或不可达'
                raise ReadError(f'节点 {node or "remote"} 不可用（{code}）：{reason}')
            if status != 200:
                raise ReadError(f'Tower 消息接口返回 HTTP {status}')
            try:
                data = json.loads(body)
            except (ValueError, UnicodeError) as exc:
                raise ReadError('Tower 消息接口返回了无效的 JSON') from exc
            if not isinstance(data, dict) or not isinstance(data.get('messages'), list):
                raise ReadError('Tower 消息接口返回了无效的记录')
            if not isinstance(data.get('session_meta'), dict):
                data = legacy_response(session_id, directory, data, final_only=final_only)
            return dict(data, source='http')

        if rejected is None:
            http_get(port, '/health')
    except (OSError, http.client.HTTPException) as exc:
        if rejected is None and (isinstance(exc, TimeoutError) or getattr(exc, 'errno', None) in {
                errno.ECONNREFUSED, errno.ETIMEDOUT,
        }):
            return None
        raise ReadError(f'无法读取 Tower 本机服务（127.0.0.1:{port}）') from exc

    if rejected is not None:
        raise ReadError(f'Tower 拒绝了本机令牌（HTTP {rejected}）')
    raise ReadError('Tower 服务在线，未找到可用的本机令牌')


def json_object(value):
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def read_snapshot(path, query):
    uri = path.resolve().as_uri() + '?mode=ro'

    def run(snapshot_uri):
        with closing(sqlite3.connect(snapshot_uri, uri=True, timeout=1)) as conn:
            no_ckpt = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
            if no_ckpt is not None and hasattr(conn, 'setconfig'):
                try:
                    conn.setconfig(no_ckpt, True)
                except sqlite3.Error:
                    pass
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN')
            return query(conn)

    try:
        return run(uri)
    except sqlite3.OperationalError as exc:
        wal = path.with_name(path.name + '-wal')
        if wal.exists() or 'unable to open database file' not in str(exc).lower():
            raise
        # Some SQLite builds need immutable mode for a WAL database whose sidecars
        # are absent. Retry normally if a writer appeared during the snapshot.
        result = run(uri + '&immutable=1')
        return run(uri) if wal.exists() else result


def observed_metadata(directory, session_id):
    meta = {}
    db_path = directory / 'board-state.sqlite3'
    if db_path.is_file():
        try:
            row = read_snapshot(db_path, lambda conn: conn.execute(
                'SELECT metadata_json FROM observed_sessions WHERE session_id=?', (session_id,),
            ).fetchone())
            if row:
                meta = json_object(row['metadata_json'])
        except sqlite3.Error:
            pass
    topics_path = directory / 'session-topics.json'
    if not topics_path.is_symlink() and topics_path.is_file():
        try:
            topics = json_object(topics_path.read_text(encoding='utf-8'))
            entry = topics.get(session_id)
            if isinstance(entry, dict):
                for key in ('group_id', 'group_name', 'topic_key', 'topic_title', 'source_kind', 'summary_one_liner', 'source_url'):
                    if isinstance(entry.get(key), str) and entry[key]:
                        meta[key] = entry[key]
        except OSError:
            pass
    return meta


def legacy_response(session_id, directory, data, *, final_only):
    """Normalize a full transcript returned by a server that ignores reader options."""
    messages = data['messages']
    team_meta = [message.get('team_meta') or {} for message in messages]
    kinds = {meta.get('kind') for meta in team_meta}
    mode = next((meta.get('mode') for meta in reversed(team_meta)
                 if meta.get('kind') == 'mode_divider'), None)
    converted = any(meta.get('imported_baseline') is True for meta in team_meta)
    has_history = bool(converted or kinds & (TEAM_CARDS | {'role_reply', 'role_live'})
                       or str(data.get('stamp') or '').startswith('team:'))
    state, updated_at = {}, None
    db_path = directory / 'teams.sqlite3'
    if db_path.is_file():
        def select_team(conn):
            return (
                conn.execute('SELECT state_json, updated_at FROM team_sessions WHERE root_session_id=?',
                             (session_id,)).fetchone(),
                conn.execute('SELECT created_at FROM team_ledger WHERE root_session_id=? ORDER BY seq DESC LIMIT 1',
                             (session_id,)).fetchone(),
            )

        try:
            session, last_entry = read_snapshot(db_path, select_team)
        except sqlite3.Error:
            pass
        else:
            has_history = has_history or session is not None or last_entry is not None
            if session is not None:
                state = json_object(session['state_json'])
                state.setdefault('enabled', True)
                converted = converted or not state.get('virtual_root')
                updated_at = session['updated_at']
            elif last_entry is not None:
                # Older versions could remove the team state when switching back to single.
                state['enabled'] = False
            if last_entry is not None:
                updated_at = max(updated_at or 0, last_entry['created_at'])
    if has_history:
        state.setdefault('enabled', mode != 'single')

    task = observed_metadata(directory, session_id)
    followup_status = (data.get('followup') or {}).get('status')
    active = (followup_status in {'starting', 'running'} or
              bool(team_meta and team_meta[-1].get('kind') == 'role_live') or
              bool((data.get('current_turn_metrics') or {}).get('active')))
    if active:
        task['status'] = 'running'
        if state.get('enabled') is True:
            state['status'] = 'running'
    elif followup_status:
        task.setdefault('status', followup_status)
    meta = session_metadata(session_id, task, state, has_history=has_history,
                            converted=converted, updated_at=updated_at)
    if final_only:
        messages = concise_messages(messages, running=meta['status'] in {'starting', 'running'})
    return dict(data, session_meta=meta, legacy_server=True, messages=messages, start=0, total=len(messages))


def ledger_message(row, meta):
    if isinstance(meta.get('single_model_message'), dict):
        return meta['single_model_message']
    kind = row['entry_kind']
    message = {'role': 'user', 'text': row['text'], 'timestamp': row['created_at']}
    if kind == 'system_trigger':
        message.update(role='event', kind=kind, phase='event')
        if meta.get('request_id'):
            message['request_id'] = meta['request_id']
        if isinstance(meta.get('trigger'), dict):
            message['trigger'] = meta['trigger']
    elif kind not in {'user', 'user_confirmation'}:
        message.update(role='assistant', phase='final_answer')
    if kind != 'user' or meta:
        message['team_meta'] = {**meta, 'kind': meta.get('kind') if kind == 'system' and meta.get('kind') else kind,
                                'role_id': row['role_id']}
    return message


def read_offline(session_id, directories, *, final_only):
    def select_ledger(conn):
        session = conn.execute(
            'SELECT state_json, updated_at FROM team_sessions WHERE root_session_id=?', (session_id,),
        ).fetchone()
        rows = conn.execute(
            'SELECT entry_kind, role_id, text, meta_json, created_at FROM team_ledger '
            'WHERE root_session_id=? ORDER BY seq', (session_id,),
        ).fetchall()
        return session, rows

    failed = []
    for directory in directories:
        db_path = directory / 'teams.sqlite3'
        if not db_path.is_file():
            continue
        try:
            session, rows = read_snapshot(db_path, select_ledger)
        except sqlite3.Error as exc:
            failed.append(f'{db_path}: {exc}')
            continue
        if session is None and not rows:
            continue

        state = json_object(session['state_json']) if session else {}
        if session:
            state.setdefault('enabled', True)
        messages = []
        converted = False
        for row in rows:
            meta = json_object(row['meta_json'])
            converted = converted or meta.get('imported_baseline') is True
            messages.append(ledger_message(row, meta))
        task = observed_metadata(directory, session_id)
        converted = converted or bool(session and state.get('virtual_root') is not True)
        latest = max([row['created_at'] for row in rows] + ([session['updated_at']] if session else []),
                     default=None)
        metadata = session_metadata(session_id, task, state, has_history=True, converted=converted, updated_at=latest)
        if final_only:
            messages = concise_messages(messages)
        return {'session_meta': metadata, 'messages': messages, 'source': 'offline_ledger',
                'start': 0, 'total': len(messages)}

    detail = f'（无法读取：{"；".join(failed)}）' if failed else ''
    raise ReadError(f'Tower 服务离线，账本中找不到会话 {session_id}{detail}')


def display_time(value):
    if value is None:
        return ''
    try:
        if isinstance(value, str) and not re.fullmatch(r'\d+(?:\.\d+)?', value):
            timestamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        else:
            seconds = float(value)
            timestamp = datetime.fromtimestamp(seconds / 1000 if seconds > 1e11 else seconds)
        return timestamp.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')
    except (OverflowError, TypeError, OSError, ValueError):
        return str(value)


def message_label(message):
    team = message.get('team_meta') or {}
    labels = {'handoff': '交接', 'gate': '终验', 'checkpoint': '检查点', 'plan': '计划',
              'mode_divider': '模式切换', 'user_confirmation': '用户作答', 'question': '问题卡'}
    kind = team.get('kind') or message.get('kind')
    if kind in labels:
        return labels[kind]
    if message.get('role') == 'user':
        return '用户'
    mention = team.get('mention') or team.get('role_id')
    return '@' + str(mention).lstrip('@') if mention else '助手'


def print_text(data, max_chars):
    meta = data['session_meta']
    messages, start, total = data['messages'], data['start'], data['total']
    node = data.get('node') or meta.get('node')
    display_id = f"{node}:{meta['session_id']}" if node else meta['session_id']
    print(f"Tower 会话 {display_id}")
    print(f"标题 {meta.get('title') or '—'}")
    mode = MODE_LABELS.get(meta.get('team_mode'), '未知')
    if meta.get('team_has_history') and not meta.get('team_enabled'):
        mode += '（当前为单 Agent）'
    print(f"模式 {mode} · 状态 {meta.get('status') or 'unknown'}")
    print(f"工作目录 {meta.get('cwd') or '—'}")
    span = f'{start + 1}–{start + len(messages)}' if messages else '无'
    print(f'消息共 {total} 条 · 展示 {span}')
    if data['source'] == 'offline_ledger':
        print('离线读取 · 显示已写入编队账本的记录')
    truncated = False
    for index, message in enumerate(messages, start + 1):
        stamp = display_time(message.get('timestamp'))
        print(f'\n#{index} {stamp + " " if stamp else ""}{message_label(message)}')
        parts = [message.get('text') or '']
        for step in message.get('tool_steps') or ():
            parts.append(step.get('summary') or step.get('title') or step.get('name') or '')
        if message.get('images'):
            parts.append(f"附件图片 {len(message['images'])} 张")
        body = '\n'.join(part for part in parts if part)
        if max_chars is not None and len(body) > max_chars:
            body = body[:max_chars] + '…'
            truncated = True
        if body:
            print(body)
    for group in data.get('pending_questions') or ():
        for question in group.get('questions') or ():
            print(f"\n待回答 · {question.get('question') or '问题卡'}")
            for option in question.get('options') or ():
                print(f"- {option.get('label') or ''}")
    if start:
        print('\n使用 --all 或调大 --tail 查看较早记录。')
    if truncated:
        print('使用 --full 查看完整正文。')


def integer_at_least(value, minimum):
    number = int(value)
    if number < minimum:
        raise argparse.ArgumentTypeError(f'必须是大于等于 {minimum} 的整数')
    return number


def limit_json_text(messages, max_chars):
    return [
        dict(message, text=message['text'][:max_chars] + '…', text_truncated=True)
        if len(message.get('text') or '') > max_chars else message
        for message in messages
    ]


def main(argv=None):
    parser = argparse.ArgumentParser(description='按 Tower 会话 ID 或 <node>:<session_id> 读取记录')
    parser.add_argument('session_id', type=parse_session_target, metavar='SESSION_ID')
    parser.add_argument('--tail', type=lambda x: integer_at_least(x, 1))
    parser.add_argument('--all', action='store_true')
    parser.add_argument('--since', type=lambda x: integer_at_least(x, 0), default=0,
                        help='跳过当前消息流中前 INDEX 条消息')
    parser.add_argument('--include-steps', action='store_true')
    parser.add_argument('--max-chars', type=lambda x: integer_at_least(x, 1), default=4000)
    parser.add_argument('--full', action='store_true', help='输出完整正文')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--port', type=int)
    parser.add_argument('--no-alias', action='store_true')
    args = parser.parse_args(argv)

    try:
        port = args.port if args.port is not None else int(next(
            (os.environ[key] for key in PORT_ENV if os.environ.get(key)), '50544',
        ))
    except ValueError:
        parser.error('端口必须是整数')
    if not 1 <= port <= 65535:
        parser.error('端口必须在 1–65535 之间')

    node, sid = args.session_id
    directories = data_directories(args.data_dir)
    tail = None
    if not args.all:
        tail = args.tail if args.tail is not None else (30 if args.since == 0 else None)
    final_only = not args.include_steps
    try:
        data = read_online(sid, directories, port, final_only=final_only, tail=tail, resolve_alias=not args.no_alias, node=node)
        if data is None:
            if node:
                data = read_direct_node(node, sid, directories, final_only=final_only, tail=tail, resolve_alias=not args.no_alias)
            else:
                data = read_offline(sid, directories, final_only=final_only)
    except ReadError as exc:
        print(exc, file=sys.stderr)
        return 1

    messages = data['messages']
    total = data.get('total', len(messages))
    response_start = data.get('start', 0)
    start = min(total, max(response_start, args.since, total - tail if tail is not None else 0))
    data.update(start=start, total=total, messages=messages[start - response_start:])
    if args.format == 'json':
        if not args.full:
            data['messages'] = limit_json_text(data['messages'], args.max_chars)
        print(json.dumps(data, ensure_ascii=False))
    else:
        print_text(data, None if args.full else args.max_chars)
    return 0


if __name__ == '__main__':
    sys.exit(main())
