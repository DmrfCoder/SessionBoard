"""Authenticated shutdown of this installation's own idle native companion."""
import json
import os
from pathlib import Path
import socket
import stat


def request(data, operation):
    data=Path(data).resolve(); endpoint=data/'native-relay-v2.sock'
    if not endpoint.exists(): return {'ok':True,'absent':True}
    info=endpoint.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=os.getuid():
        raise RuntimeError('Unrecognized native connection owner')
    token=(data/'token').read_text().strip()
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(8);client.connect(str(endpoint))
        client.sendall((json.dumps({'op':operation,'token':token})+'\n').encode())
        reply=b''
        while b'\n' not in reply:
            part=client.recv(65536)
            if not part:raise RuntimeError('Native lifecycle response was interrupted')
            reply+=part
            if len(reply)>131072:raise RuntimeError('Native lifecycle response is too large')
    return json.loads(reply.split(b'\n',1)[0])


def ensure_idle(data):
    result=request(data,'health')
    if result.get('absent'):return result
    if result.get('data_dir')!=str(Path(data).resolve()):
        raise RuntimeError('Native connection has not loaded this independent lifecycle protocol; reload its MCP first')
    if result.get('pending_requests',0):
        raise RuntimeError('An original-session request is in flight; wait before uninstalling')
    return result


def shutdown(data):
    ensure_idle(data)
    result=request(data,'shutdown')
    if not result.get('ok'):
        raise RuntimeError('Native connection did not acknowledge shutdown: '+str(result.get('error','unknown'))[:200])
    return result
