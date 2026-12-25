#!/usr/bin/env python3
"""Stable Antigravity MCP shim: exec the installed runtime's desktop-plugin MCP server.

Resolves the latest immutable release from `runtime-location.json` under
`DATA/runtime/releases` and execs `scripts/tower_orchestration_mcp.py --desktop-plugin`.
When SessionBoard is uninstalled or mid-upgrade, serves a fail-closed empty stdio loop.
"""
import json
import os
from pathlib import Path
import sys


def data_dir():
    return Path(os.environ.get('BOARD_DATA_DIR') or (Path.home() / '.codex/session-board-ui'))


def resolve_runtime_mcp(data):
    """Return `(root, mcp_script)` for a valid installed release, or None."""
    try:
        if (data / 'service-disabled.json').is_file():
            return None
        location = json.loads((data / 'runtime-location.json').read_text(encoding='utf-8'))
        if not isinstance(location, dict) or not isinstance(location.get('root'), str):
            return None
        root = Path(location['root']).resolve()
        releases = (data / 'runtime/releases').resolve()
        if releases not in root.parents:
            return None
        target = root / 'scripts/tower_orchestration_mcp.py'
        if target.is_symlink() or not target.is_file():
            return None
        return root, target
    except (OSError, ValueError, TypeError):
        return None


def _serve_fail_closed():
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    while True:
        line = source.readline()
        if not line:
            return 0
        if not line.strip():
            continue
        framed = line.lower().startswith(b'content-length:')
        try:
            if framed:
                length = int(line.split(b':', 1)[1].strip())
                if not 0 < length <= 4 * 1024 * 1024:
                    return 0
                while True:
                    header = source.readline()
                    if not header or not header.strip():
                        break
                body = source.read(length)
            else:
                body = line
            req = json.loads(body)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(req, dict) or 'id' not in req:
            continue
        method = req.get('method', '')
        if method == 'initialize':
            result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {'listChanged': False}},
                      'serverInfo': {'name': 'tower-orchestration-desktop', 'version': '1.2.0'}}
        elif method == 'ping':
            result = {}
        elif method == 'tools/list':
            result = {'tools': []}
        elif method == 'tools/call':
            result = {'content': [{'type': 'text', 'text': '{"ok":false,"error":"runtime_unavailable"}'}],
                      'isError': True}
        else:
            resp = {'jsonrpc': '2.0', 'id': req['id'], 'error': {'code': -32601, 'message': 'Method not found'}}
            encoded = json.dumps(resp).encode('utf-8')
            sink.write((b'Content-Length: %d\r\n\r\n' % len(encoded) + encoded) if framed else encoded + b'\n')
            sink.flush()
            continue
        encoded = json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': result}).encode('utf-8')
        sink.write((b'Content-Length: %d\r\n\r\n' % len(encoded) + encoded) if framed else encoded + b'\n')
        sink.flush()


def main():
    data = data_dir()
    resolved = resolve_runtime_mcp(data)
    if resolved is None:
        return _serve_fail_closed()
    _root, target = resolved
    env = dict(os.environ)
    env['BOARD_DATA_DIR'] = str(data)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    os.execve(sys.executable, [sys.executable, '-B', str(target), '--desktop-plugin'], env)


if __name__ == '__main__':
    sys.exit(main())
