#!/usr/bin/env python3
"""Per-session stdio MCP bridge; never changes host-global configuration."""
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tatai.core.orchestration.control_mcp import OrchestrationMCPServer


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BoardTransport:
    def __init__(self, environ=None):
        env = os.environ if environ is None else environ
        self.url = env.get('TOWER_BOARD_URL', 'http://127.0.0.1:8765').rstrip('/')
        parsed = urlsplit(self.url)
        if (parsed.scheme != 'http' or parsed.hostname not in ('localhost', '127.0.0.1', '::1')
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ('', '/')):
            raise ValueError('Board URL must be a local HTTP origin')
        self.board_token = env.get('TOWER_BOARD_TOKEN', '').strip()
        if not self.board_token and env.get('TOWER_BOARD_TOKEN_FILE'):
            try:
                self.board_token = Path(env['TOWER_BOARD_TOKEN_FILE']).read_text().strip()
            except OSError:
                self.board_token = ''
        self.step_token = env.get('TOWER_TEAM_STEP_TOKEN', '').strip()
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())

    def request(self, path, payload=None):
        if not self.board_token or not self.step_token:
            raise PermissionError('Missing board or step credentials')
        data = None if payload is None else json.dumps(payload).encode('utf-8')
        request = Request(self.url + '/internal/team/control/' + path, data=data,
                          headers={'X-Board-Token': self.board_token,
                                   'X-Tower-Step-Token': self.step_token,
                                   'Content-Type': 'application/json'})
        with self.opener.open(request, timeout=10) as response:
            return json.loads(response.read(4 * 1024 * 1024))

    def tools(self):
        return self.request('tools')

    def invoke(self, name, arguments):
        return self.request('invoke', {'name': name, 'arguments': arguments})


def main():
    transport = BoardTransport()
    server = OrchestrationMCPServer(transport.invoke, step_token=transport.step_token,
        is_coordinator=os.environ.get('TOWER_TEAM_IS_COORDINATOR', '').lower() in ('1', 'true', 'yes'),
        tools_provider=transport.tools)
    server.serve()


if __name__ == '__main__':
    main()
