"""TRAE project Hook client for the same authenticated session-board service."""
import http.client
import json
import os
from pathlib import Path
import sys
import argparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(1, str(ROOT))

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

_ENV_DATA_DIR = _identity.ENV_DATA_DIR if _identity else 'BOARD_DATA_DIR'
_ENV_PORT = _identity.ENV_PORT if _identity else 'BOARD_PORT'
_DEFAULT_PORT = str(_identity.DEFAULT_PORT) if _identity else '50544'
_DEFAULT_DATA_DIR = (
    Path.home() / _identity.DATA_DIR_PARENT / _identity.DATA_DIR_NAME
    if _identity else Path.home() / '.codex/session-board-ui'
)

DATA_DIR = Path(os.environ.get(_ENV_DATA_DIR) or _DEFAULT_DATA_DIR)
ENTRY_POST_TIMEOUT = 8.0


def _spool_observation(payload):
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(1, str(ROOT))
        from tatai.core.hook_spool import try_spool_event
        return try_spool_event(DATA_DIR, '/internal/trae-hooks', payload)
    except Exception:
        return None


def in_workspace(payload,workspace):
    if not workspace:
        return True
    target=Path(workspace).resolve()
    roots=payload.get('workspace_roots') or []
    if isinstance(roots,list) and any(isinstance(root,str) and Path(root).resolve()==target for root in roots):
        return True
    cwd=payload.get('cwd')
    return isinstance(cwd,str) and (Path(cwd).resolve()==target or target in Path(cwd).resolve().parents)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace',type=Path)
    args=parser.parse_args()
    raw = sys.stdin.buffer.read(2*1024*1024+1)
    payload = None
    workspace_ok = False
    posted = False
    http_status = None
    try:
        if len(raw)>2*1024*1024:
            raise ValueError('Hook 输入过长')
        payload=json.loads(raw)
        if not isinstance(payload,dict):
            raise ValueError('Hook 输入无效')
        if not in_workspace(payload,args.workspace):
            return
        workspace_ok = True
        token=(DATA_DIR/'token').read_text().strip()
        client=http.client.HTTPConnection('127.0.0.1',int(os.environ.get(_ENV_PORT,_DEFAULT_PORT)),timeout=ENTRY_POST_TIMEOUT)
        try:
            client.request('POST','/internal/trae-hooks',body=json.dumps(payload,ensure_ascii=False).encode(),
                           headers={'Content-Type':'application/json','X-Board-Token':token})
            response=client.getresponse()
            http_status = response.status
            value=json.loads(response.read(2*1024*1024+1))
            if response.status!=200:
                raise ValueError(value.get('error') or '服务未接收 Hook')
            posted = True
            output=value.get('output')
        finally:
            client.close()
    except Exception:
        if workspace_ok and not posted and isinstance(payload, dict) and http_status not in {400, 403}:
            _spool_observation(payload)
        # Observation is independent of business execution. An offline board
        # never blocks tools or completion in the original TRAE conversation.
        output = None
    if output:
        print(json.dumps(output,ensure_ascii=False))


if __name__=='__main__':
    main()
