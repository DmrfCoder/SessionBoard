"""Authenticated transport to the installed TRAE extension, never a model runner."""
import hashlib
import json
import os
from pathlib import Path
import socket
import time

import session_hosts

PROTOCOL = 1


class NotSent(Exception):
    pass


def socket_path(workspace):
    key = hashlib.sha256(str(Path(workspace).resolve()).encode()).hexdigest()[:16]
    return '/tmp/session-board-trae-'+str(os.getuid())+'-'+key+'.sock'


def rpc(workspace, payload):
    token = (session_hosts.DATA_DIR/'token').read_text().strip()
    body = json.dumps({'protocol':PROTOCOL, 'token':token, 'workspace':str(Path(workspace).resolve()),
                       **payload}, ensure_ascii=False).encode()+b'\n'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        try:
            client.connect(socket_path(workspace))
        except OSError as exc:
            raise NotSent('TRAE 原生扩展尚未连接') from exc
        client.sendall(body)
        response = b''
        while b'\n' not in response and len(response) <= 262144:
            part = client.recv(8192)
            if not part:
                raise RuntimeError('TRAE 扩展回执连接中断，未自动重发')
            response += part
    result = json.loads(response.split(b'\n',1)[0])
    if not isinstance(result, dict) or result.get('protocol') != PROTOCOL:
        raise RuntimeError('TRAE 扩展回执协议不一致')
    return result


def health():
    workspaces = {}
    if session_hosts.DB.is_file():
        from contextlib import closing
        import sqlite3
        with closing(sqlite3.connect(session_hosts.DB)) as db:
            db.execute('PRAGMA query_only=ON')
            workspaces = {row[0]:row[1] for row in db.execute(
                "SELECT cwd,native_session_id FROM session_hosts WHERE provider='trae' AND cwd IS NOT NULL")}
        session_hosts._ensure_wal_keeper(session_hosts.DB, harden_permissions=True)
    results = []
    for workspace in sorted(workspaces):
        try:
            result = rpc(workspace, {'method':'health','nativeSessionId':workspaces[workspace]})
        except (OSError, ValueError, RuntimeError, NotSent) as exc:
            result = {'ready':False, 'error':str(exc)}
        results.append({'workspace':workspace, **result})
    return results


def tick(eligible):
    """Recover through the durable relay journal; ambiguous sends are never repeated."""
    for row in session_hosts.pending_native():
        target = session_hosts.owner(row['session_id'])
        workspace = target.get('cwd')
        if not workspace:
            continue
        new_send = row['state'] == 'queued'
        try:
            if row['state'] == 'queued':
                if time.time()-row['updated_at'] < 3:
                    continue
                row = session_hosts.reserve_native(row['request_id'], eligible)
                if not row:
                    continue
                result = rpc(workspace, {'method':'send', 'requestId':row['request_id'],
                                        'nativeSessionId':target['native_session_id'],
                                        'nonce':row['native_nonce'], 'prompt':session_hosts.native_prompt(row)})
            else:
                result = rpc(workspace, {'method':'receipt', 'requestId':row['request_id'],
                                        'nativeSessionId':target['native_session_id'],
                                        'nonce':row['native_nonce'], 'prompt':session_hosts.native_prompt(row)})
            if result.get('notSent') is True:
                session_hosts.native_outcome(row['request_id'], 'queued', result.get('error'),
                                             fallback=result.get('offline') is True and not session_hosts.is_probe(row['request_id']))
            elif result.get('state') in {'invoking','responded'}:
                session_hosts.native_outcome(row['request_id'], 'waking')
            else:
                session_hosts.native_outcome(row['request_id'], 'uncertain',
                                             result.get('error') or '原生请求状态待核对，未自动重发')
        except NotSent as exc:
            session_hosts.native_outcome(row['request_id'],
                'queued' if new_send else 'uncertain', str(exc),
                fallback=new_send and not session_hosts.is_probe(row['request_id']))
        except (OSError, ValueError, RuntimeError) as exc:
            session_hosts.native_outcome(row['request_id'], 'uncertain', str(exc))



_worker_started = False
_worker_lock = __import__('threading').Lock()


def start_worker(eligible=None):
    """Run only this board's TRAE queue; never consult another project's state."""
    import threading
    global _worker_started
    if eligible is None:
        eligible = lambda row: (session_hosts.REQUEST_ID.fullmatch(row.get('request_id', '')) is not None
                                and session_hosts.owner(row['session_id'])['provider'] == 'trae')
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
    def run():
        while True:
            try:
                tick(eligible)
            except Exception:
                # Durable request states retain failures and uncertain sends.
                # Failure of observation must never restart an executor.
                pass
            time.sleep(1)
    threading.Thread(target=run, name='board-trae-dispatch', daemon=True).start()
