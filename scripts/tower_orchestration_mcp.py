#!/usr/bin/env python3
"""Per-session & desktop-plugin stdio MCP bridge; never changes host-global configuration."""
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tatai.core.orchestration.control_mcp import OrchestrationMCPServer

DEFAULT_DESKTOP_PORT = 50544
DESKTOP_ACTIONS = (
    'dispatch_tasks',
    'submit_result',
    'wait_or_confirm',
    'cancel_or_replan',
    'publish_spec',
    'read_context',
    'update_blackboard',
)
DESKTOP_CONTROL_TOOL = {
    'name': 'tower_team_control',
    'description': 'Tower multi-agent orchestration structured control tool (active team sessions only).',
    'inputSchema': {
        'type': 'object',
        'properties': {
            'action': {'type': 'string', 'enum': list(DESKTOP_ACTIONS)},
            'payload': {'type': 'object'},
            '_tower_call_id': {'type': 'string'},
        },
        'required': ['action', 'payload'],
        'additionalProperties': False,
    },
}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_local_origin(raw_url):
    url = str(raw_url or '').strip().rstrip('/')
    parsed = urlsplit(url)
    if (parsed.scheme != 'http' or parsed.hostname not in ('localhost', '127.0.0.1', '::1')
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ('', '/')):
        raise ValueError('Board URL must be a local HTTP origin')
    return url


class BoardTransport:
    def __init__(self, environ=None, *, tools_max_attempts=4,
                 tools_retry_delays=(0.25, 0.5, 1.0), tools_timeout=2.5,
                 sleep_fn=time.sleep):
        env = os.environ if environ is None else environ
        self.url = _validate_local_origin(env.get('TOWER_BOARD_URL', 'http://127.0.0.1:8765'))
        self.board_token = env.get('TOWER_BOARD_TOKEN', '').strip()
        if not self.board_token and env.get('TOWER_BOARD_TOKEN_FILE'):
            try:
                self.board_token = Path(env['TOWER_BOARD_TOKEN_FILE']).read_text(encoding='utf-8').strip()
            except OSError:
                self.board_token = ''
        self.step_token = env.get('TOWER_TEAM_STEP_TOKEN', '').strip()
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())
        self.tools_max_attempts = max(1, min(4, int(tools_max_attempts)))
        self.tools_retry_delays = tuple(tools_retry_delays)
        self.tools_timeout = tools_timeout
        self.sleep_fn = sleep_fn

    def request(self, path, payload=None, timeout=10):
        if not self.board_token or not self.step_token:
            raise PermissionError('Missing board or step credentials')
        data = None if payload is None else json.dumps(payload).encode('utf-8')
        request = Request(self.url + '/internal/team/control/' + path, data=data,
                          headers={'X-Board-Token': self.board_token,
                                   'X-Tower-Step-Token': self.step_token,
                                   'Content-Type': 'application/json'})
        with self.opener.open(request, timeout=timeout) as response:
            return json.loads(response.read(4 * 1024 * 1024))

    def tools(self):
        for attempt in range(self.tools_max_attempts):
            try:
                return self.request('tools', timeout=self.tools_timeout)
            except PermissionError:
                raise
            except HTTPError as exc:
                if exc.code not in (502, 503, 504) or attempt + 1 == self.tools_max_attempts:
                    raise
            except (URLError, OSError):
                if attempt + 1 == self.tools_max_attempts:
                    raise
            delays = self.tools_retry_delays
            self.sleep_fn(delays[min(attempt, len(delays) - 1)] if delays else 0)

    def invoke(self, name, arguments):
        return self.request('invoke', {'name': name, 'arguments': arguments})


class DesktopBoardTransport:
    """Ticket-authenticated local HTTP transport for desktop plugin `--desktop-plugin` mode."""

    def __init__(self, environ=None):
        self.env = dict(os.environ if environ is None else environ)
        self.data_dir = Path(self.env.get('BOARD_DATA_DIR') or self.env.get('TOWER_DATA_DIR')
                             or self.env.get('TATAI_DATA_DIR') or (Path.home() / '.codex/session-board-ui'))
        self.url = _validate_local_origin(self._resolve_url())
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _resolve_url(self):
        explicit = (self.env.get('TOWER_BOARD_URL') or '').strip()
        if explicit:
            return explicit
        port = DEFAULT_DESKTOP_PORT
        raw_port = (self.env.get('BOARD_PORT') or '').strip()
        if not raw_port:
            try:
                raw_port = (self.data_dir / 'port').read_text(encoding='utf-8').strip()
            except OSError:
                raw_port = ''
        if raw_port:
            try:
                parsed = int(raw_port)
                if 1 <= parsed <= 65535:
                    port = parsed
            except ValueError:
                pass
        return f'http://127.0.0.1:{port}'

    def _read_board_token(self):
        direct = (self.env.get('TOWER_BOARD_TOKEN') or '').strip()
        if direct:
            return direct
        token_file = Path(self.env.get('TOWER_BOARD_TOKEN_FILE') or (self.data_dir / 'token'))
        try:
            return token_file.read_text(encoding='utf-8').strip()
        except OSError:
            return ''

    def invoke_with_ticket(self, tool_name, payload, call_id):
        board_token = self._read_board_token()
        if not board_token or not call_id:
            raise PermissionError('Missing board token or call ticket')
        body = json.dumps({'name': tool_name, 'arguments': payload, 'call_id': call_id}).encode('utf-8')
        request = Request(self.url + '/internal/team/control/invoke', data=body,
                          headers={'X-Board-Token': board_token,
                                   'Content-Type': 'application/json'})
        with self.opener.open(request, timeout=10) as response:
            return json.loads(response.read(4 * 1024 * 1024))


class DesktopPluginMCPServer(OrchestrationMCPServer):
    """Single-tool desktop plugin MCP server; strictly requires PreToolUse-injected `_tower_call_id`."""

    def __init__(self, invoker):
        super().__init__(invoker, step_token='', is_team_session=False, is_coordinator=False)
        self._desktop_invoker = invoker

    def handle(self, request):
        if not isinstance(request, dict) or request.get('jsonrpc') != '2.0' or not isinstance(request.get('method'), str):
            return self._error(None, -32600, 'Invalid JSON-RPC request')
        request_id, method = request.get('id'), request['method']
        if 'id' not in request:
            return None
        params = request.get('params', {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, 'Params must be an object')
        if method == 'initialize':
            result = {'protocolVersion': params.get('protocolVersion', '2024-11-05'),
                      'capabilities': {'tools': {'listChanged': False}},
                      'serverInfo': {'name': 'tower-orchestration-desktop', 'version': '1.2.0'}}
        elif method == 'ping':
            result = {}
        elif method == 'tools/list':
            result = {'tools': [DESKTOP_CONTROL_TOOL]}
        elif method == 'tools/call':
            result = self._handle_desktop_call(params)
        else:
            return self._error(request_id, -32601, 'Method not found')
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}

    def _handle_desktop_call(self, params):
        name = params.get('name')
        arguments = params.get('arguments')
        if name != 'tower_team_control':
            return self._tool_result({'ok': False, 'error': 'permission_denied'}, is_error=True)
        if not isinstance(arguments, dict):
            return self._tool_result({'ok': False, 'error': 'validation_failed'}, is_error=True)
        call_id = arguments.get('_tower_call_id')
        if not isinstance(call_id, str) or not call_id.strip():
            return self._tool_result(
                {'ok': False, 'error': 'permission_denied', 'message': '仅限多 Agent 编排活跃会话使用'},
                is_error=True,
            )
        action = arguments.get('action')
        payload = arguments.get('payload')
        if not isinstance(action, str) or action not in DESKTOP_ACTIONS:
            return self._tool_result(
                {'ok': False, 'error': 'validation_failed', 'message': 'Unsupported action'},
                is_error=True,
            )
        if not isinstance(payload, dict):
            return self._tool_result(
                {'ok': False, 'error': 'validation_failed', 'message': 'Payload must be an object'},
                is_error=True,
            )
        try:
            response = self._desktop_invoker('tower_' + action, payload, call_id.strip())
        except HTTPError as exc:
            err = 'permission_denied' if exc.code == 403 else 'transport_unavailable'
            return self._tool_result({'ok': False, 'error': err}, is_error=True)
        except PermissionError:
            return self._tool_result({'ok': False, 'error': 'permission_denied'}, is_error=True)
        except Exception:
            return self._tool_result({'ok': False, 'error': 'transport_unavailable'}, is_error=True)
        is_err = isinstance(response, dict) and response.get('ok') is False
        return self._tool_result(response, is_error=is_err)

    @staticmethod
    def _tool_result(payload, *, is_error):
        return {
            'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}],
            'isError': bool(is_error),
        }


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if '--desktop-plugin' in args:
        transport = DesktopBoardTransport()
        server = DesktopPluginMCPServer(transport.invoke_with_ticket)
        server.serve()
        return
    transport = BoardTransport()
    server = OrchestrationMCPServer(transport.invoke, step_token=transport.step_token,
        is_coordinator=os.environ.get('TOWER_TEAM_IS_COORDINATOR', '').lower() in ('1', 'true', 'yes'),
        allow_submit_result=os.environ.get('TOWER_TEAM_ALLOW_SUBMIT_RESULT', '').lower() in ('1', 'true', 'yes'),
        tools_provider=transport.tools)
    server.serve()


if __name__ == '__main__':
    main()
