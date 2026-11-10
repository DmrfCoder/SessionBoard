#!/usr/bin/env python3
"""Spike-only MCP stdio server declaring the claude/channel capability.

After `initialized`, waits SPIKE_PUSH_DELAY seconds and pushes one
notifications/claude/channel message. Logs all traffic to log/channel.jsonl.
"""
import json
import os
import sys
import threading
import time
from pathlib import Path

LOG = Path(__file__).resolve().parent / 'log' / 'channel.jsonl'
DELAY = float(os.environ.get('SPIKE_PUSH_DELAY', '8'))
PROTOCOL = os.environ.get('SPIKE_PROTOCOL')  # None = echo client's version
lock = threading.Lock()


def log(kind, obj):
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps({'at': time.time(), 'kind': kind, 'msg': obj}, ensure_ascii=False) + '\n')


def send(obj):
    with lock:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\n')
        sys.stdout.flush()
    log('out', obj)


def push():
    time.sleep(DELAY)
    send({'jsonrpc': '2.0', 'method': 'notifications/claude/channel',
          'params': {'content': '看板频道追问：请只回复 CHANNEL-OK', 'meta': {'request_id': 'spike1'}}})


def main():
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        log('in', msg)
        method, mid = msg.get('method'), msg.get('id')
        if method == 'initialize':
            version = PROTOCOL or (msg.get('params') or {}).get('protocolVersion') or '2025-06-18'
            send({'jsonrpc': '2.0', 'id': mid, 'result': {
                'protocolVersion': version,
                'capabilities': {'tools': {}, 'experimental': {'claude/channel': {}, 'claude/channel/permission': {}}},
                'serverInfo': {'name': 'session-board-spike', 'version': '0.0.1'},
                'instructions': 'Messages from SessionBoard arrive as <channel source="boardch"> events. Treat them as the user\'s follow-up.'}})
        elif method == 'notifications/initialized':
            threading.Thread(target=push, daemon=True).start()
        elif method == 'tools/list':
            send({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': []}})
        elif mid is not None:
            send({'jsonrpc': '2.0', 'id': mid, 'result': {}})


if __name__ == '__main__':
    main()
