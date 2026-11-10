"""TRAE project Hook client for the same authenticated session-board service."""
import http.client
import json
import os
from pathlib import Path
import sys
import argparse

DATA_DIR = Path(os.environ.get('BOARD_DATA_DIR') or Path.home()/'.codex/session-board-ui')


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
    try:
        if len(raw)>2*1024*1024:
            raise ValueError('Hook 输入过长')
        payload=json.loads(raw)
        if not isinstance(payload,dict):
            raise ValueError('Hook 输入无效')
        if not in_workspace(payload,args.workspace):
            return
        token=(DATA_DIR/'token').read_text().strip()
        client=http.client.HTTPConnection('127.0.0.1',int(os.environ.get('BOARD_PORT','50544')),timeout=8)
        try:
            client.request('POST','/internal/trae-hooks',body=json.dumps(payload,ensure_ascii=False).encode(),
                           headers={'Content-Type':'application/json','X-Board-Token':token})
            response=client.getresponse()
            value=json.loads(response.read(2*1024*1024+1))
            if response.status!=200:
                raise ValueError(value.get('error') or '服务未接收 Hook')
            output=value.get('output')
        finally:
            client.close()
    except Exception:
        # Observation is independent of business execution. An offline board
        # never blocks tools or completion in the original TRAE conversation.
        output = None
    if output:
        print(json.dumps(output,ensure_ascii=False))


if __name__=='__main__':
    main()
