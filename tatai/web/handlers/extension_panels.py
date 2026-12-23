"""Owner-only endpoints for locally registered extension panels."""

from tatai.core import archive_bridge
from tatai.remote.routes import PANEL_LIST_PATH, PANEL_PAGE_RE, PANEL_RPC_MAX_BODY, PANEL_RPC_RE


class ExtensionPanelHandlers:
    def _deny_panel_guest(self):
        if self.current_principal().kind == 'share_guest':
            self.send_json(403, {'error': 'forbidden'})
            return True
        return False

    def handle_extension_panels(self):
        if self._deny_panel_guest():
            return
        self.send_json(200, {'ok': True, 'panels': archive_bridge.list_ui_panels()})

    def handle_extension_panel_page(self, extension_id):
        if self._deny_panel_guest():
            return
        result = archive_bridge.fetch_extension_panel_page(extension_id)
        if result.error_kind:
            status = {'not_found': 404, 'timeout': 504}.get(result.error_kind, 502)
            self.send_json(status, {'error': result.detail})
            return
        self.send_json(200, result.data)

    def handle_extension_panel_rpc(self, extension_id):
        if self._deny_panel_guest():
            return
        try:
            payload = self.read_browser_json(PANEL_RPC_MAX_BODY)
        except PermissionError:
            self.send_json(403, {'error': 'Invalid request origin'})
            return
        except (ValueError, RecursionError):
            self.send_json(400, {'error': 'Invalid JSON request'})
            return
        if not isinstance(payload, dict):
            self.send_json(400, {'error': 'Expected a JSON object'})
            return
        timeout_ms = payload.get('timeout_ms', 30000)
        if type(timeout_ms) is not int or not 1000 <= timeout_ms <= 120000:
            self.send_json(400, {'error': 'Invalid extension request timeout'})
            return
        status, data = archive_bridge.proxy_extension_panel_rpc(
            extension_id, method=payload.get('method'), rel_path=payload.get('path'),
            query=payload.get('query'), body=payload.get('body'), timeout=timeout_ms / 1000,
        )
        self.send_json(status, data)


EXTENSION_PANEL_GET_ROUTES = [
    (lambda path: path == PANEL_LIST_PATH, lambda self, path, match: self.handle_extension_panels()),
    (PANEL_PAGE_RE.fullmatch, lambda self, path, match: self.handle_extension_panel_page(match[1])),
]
EXTENSION_PANEL_POST_ROUTES = [
    (PANEL_RPC_RE.fullmatch, lambda self, path, match: self.handle_extension_panel_rpc(match[1])),
]
