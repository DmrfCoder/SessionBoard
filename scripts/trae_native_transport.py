"""Authenticated transport to the installed TRAE extension, never a model runner."""
import hashlib
import json
import os
from pathlib import Path
import socket
import time
import threading

import session_hosts

PROTOCOL = 1
WORKER_MIN_INTERVAL = 1.0
WORKER_MAX_INTERVAL = 15.0
_wake_event = threading.Event()


def wake_worker():
    _wake_event.set()


def _next_idle_interval(current, has_pending):
    return (WORKER_MIN_INTERVAL if has_pending else
            min(WORKER_MAX_INTERVAL, max(WORKER_MIN_INTERVAL, float(current)) * 2.0))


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
    workspaces = {row['cwd']: row['native_session_id']
                  for row in session_hosts.observed_sessions(False, provider='trae')
                  if row.get('cwd') is not None}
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
    pending = session_hosts.pending_native()
    for row in pending:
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

    return len(pending)


_worker_started = False
_worker_lock = threading.Lock()


def start_worker(eligible=None):
    """Run only this board's TRAE queue; never consult another project's state."""
    global _worker_started
    if eligible is None:
        eligible = lambda row: (session_hosts.REQUEST_ID.fullmatch(row.get('request_id', '')) is not None
                                and session_hosts.owner(row['session_id'])['provider'] == 'trae')
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
    def run():
        interval = WORKER_MIN_INTERVAL
        while True:
            pending_count = 0
            try:
                pending_count = tick(eligible)
            except Exception:
                # Durable request states retain failures and uncertain sends.
                # Failure of observation must never restart an executor.
                pass
            interval = _next_idle_interval(interval, bool(pending_count))
            if _wake_event.wait(interval):
                _wake_event.clear()
                interval = WORKER_MIN_INTERVAL
    threading.Thread(target=run, name='board-trae-dispatch', daemon=True).start()
