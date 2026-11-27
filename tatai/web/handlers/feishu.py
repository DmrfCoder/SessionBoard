"""HTTP handlers for Feishu direct-channel settings, connection tests, status and reconnect.

Security boundary:
- Every ``/api/feishu/*`` endpoint requires a local principal (``self.from_local_browser() == True``);
  remote devices always receive ``403`` so they can never read or tamper with Feishu bot settings or
  App Secret credentials.
- Write endpoints additionally enforce browser CSRF ``Origin`` checks (``self.valid_write_origin()``).
- ``app_secret`` is strictly write-only: never returned in any response and always scrubbed from errors.
"""

import json

from tatai.integrations.feishu.errors import (
    FeishuAuthError,
    FeishuConfigError,
    FeishuError,
    FeishuUnavailable,
    scrub,
)
from tatai.integrations.feishu.settings import FeishuStorageError


class FeishuHandlers:
    """Mixin on Handler implementing ``/api/feishu/*`` management and onboarding endpoints."""

    def _require_local_feishu_admin(self):
        principal = self.current_principal()
        if self.from_local_browser() or (principal.authenticated and principal.kind == 'remote_device'):
            return True
        self.send_json(403, {'error': 'forbidden', 'message': '飞书通知管理接口需要已认证的看板会话'})
        return False

    def _read_required_feishu_json(self, limit=16384):
        if not self.valid_write_origin():
            raise PermissionError('origin')
        content_type = self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if content_type != 'application/json':
            raise ValueError('请求体必须为 application/json')
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise ValueError('无效的请求体长度') from None
        if not 0 < length <= limit:
            raise ValueError('请求体长度无效或超出上限')
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError('请求体必须是 JSON 对象')
        return payload

    def _read_optional_feishu_json(self, limit=8192):
        if not self.valid_write_origin():
            raise PermissionError('origin')
        raw_len = self.headers.get('Content-Length')
        if raw_len is None or raw_len == '':
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError('无效的请求体长度') from None
        if length == 0:
            return {}
        if not 0 < length <= limit:
            raise ValueError('请求体过大')
        content_type = self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if content_type != 'application/json':
            raise ValueError('请求体必须为 application/json')
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError('请求体必须是 JSON 对象')
        return payload

    def handle_feishu_status(self):
        if not self._require_local_feishu_admin():
            return
        self.send_json(200, self.server.feishu_status())

    def handle_feishu_settings_get(self):
        if not self._require_local_feishu_admin():
            return
        try:
            settings = self.server.feishu_settings()
        except FeishuStorageError as exc:
            self.send_json(503, {'error': scrub(exc, 240)})
            return
        except FeishuConfigError as exc:
            self.send_json(500, {'error': scrub(exc, 240), 'field': exc.field})
            return
        self.send_json(200, settings)

    def handle_feishu_settings_put(self):
        if not self._require_local_feishu_admin():
            return
        try:
            payload = self._read_required_feishu_json(16384)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': scrub(exc, 240)})
            return
        try:
            saved = self.server.configure_feishu(payload)
        except FeishuConfigError as exc:
            self.send_json(400, {'error': scrub(exc, 240), 'field': exc.field})
            return
        except FeishuStorageError as exc:
            self.send_json(503, {'error': scrub(exc, 240)})
            return
        except FeishuUnavailable as exc:
            self.send_json(503, {'error': scrub(exc, 240), 'status': self.server.feishu_status()})
            return
        self.send_json(200, {'ok': True, 'settings': saved, 'status': self.server.feishu_status()})

    def handle_feishu_test_token(self):
        if not self._require_local_feishu_admin():
            return
        try:
            payload = self._read_optional_feishu_json(8192)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': scrub(exc, 240)})
            return
        try:
            result = self.server.feishu_service().test_token(payload)
        except FeishuConfigError as exc:
            self.send_json(400, {'ok': False, 'error': scrub(exc, 240), 'field': exc.field})
            return
        except FeishuAuthError as exc:
            self.send_json(400, {'ok': False, 'error': scrub(exc, 240), 'code': exc.code})
            return
        except FeishuStorageError as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240)})
            return
        except FeishuError as exc:
            self.send_json(502, {'ok': False, 'error': scrub(exc, 240), 'code': exc.code})
            return
        self.send_json(200, result)

    def handle_feishu_test_card(self):
        if not self._require_local_feishu_admin():
            return
        try:
            payload = self._read_optional_feishu_json(4096)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': scrub(exc, 240)})
            return
        try:
            result = self.server.feishu_service().send_test_card(payload)
        except FeishuConfigError as exc:
            self.send_json(400, {'ok': False, 'error': scrub(exc, 240), 'field': exc.field})
            return
        except FeishuAuthError as exc:
            self.send_json(400, {'ok': False, 'error': scrub(exc, 240), 'code': exc.code})
            return
        except FeishuStorageError as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240)})
            return
        except FeishuError as exc:
            self.send_json(502, {'ok': False, 'error': scrub(exc, 240), 'code': exc.code})
            return
        self.send_json(200, result)

    def handle_feishu_reconnect(self):
        if not self._require_local_feishu_admin():
            return
        try:
            self._read_optional_feishu_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': scrub(exc, 240)})
            return
        try:
            status = self.server.feishu_service().reconnect()
        except FeishuConfigError as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240), 'field': exc.field})
            return
        except FeishuUnavailable as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240), 'status': self.server.feishu_status()})
            return
        except FeishuStorageError as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240)})
            return
        except FeishuError as exc:
            self.send_json(502, {'ok': False, 'error': scrub(exc, 240), 'code': exc.code})
            return
        self.send_json(200, {'ok': True, 'status': status})

    def handle_feishu_bind_code(self):
        if not self._require_local_feishu_admin():
            return
        try:
            self._read_optional_feishu_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': scrub(exc, 240)})
            return
        try:
            result = self.server.feishu_service().request_shared_bind_code()
        except FeishuConfigError as exc:
            self.send_json(400, {'ok': False, 'error': scrub(exc, 240), 'field': exc.field})
            return
        except FeishuUnavailable as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240), 'status': self.server.feishu_status()})
            return
        except FeishuStorageError as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240)})
            return
        except FeishuError as exc:
            self.send_json(502, {'ok': False, 'error': scrub(exc, 240), 'code': exc.code})
            return
        self.send_json(200, result)

    def handle_feishu_bind_target(self):
        if not self._require_local_feishu_admin():
            return
        try:
            payload = self._read_required_feishu_json(4096)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': scrub(exc, 240)})
            return
        try:
            result = self.server.feishu_service().bind_shared_target(payload)
        except FeishuConfigError as exc:
            self.send_json(400, {'ok': False, 'error': scrub(exc, 240), 'field': exc.field})
            return
        except FeishuUnavailable as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240), 'status': self.server.feishu_status()})
            return
        except FeishuStorageError as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240)})
            return
        except FeishuError as exc:
            self.send_json(502, {'ok': False, 'error': scrub(exc, 240), 'code': exc.code})
            return
        self.send_json(200, result)

    def handle_feishu_unbind(self):
        if not self._require_local_feishu_admin():
            return
        try:
            self._read_optional_feishu_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': scrub(exc, 240)})
            return
        try:
            result = self.server.feishu_service().unbind_shared()
        except FeishuStorageError as exc:
            self.send_json(503, {'ok': False, 'error': scrub(exc, 240)})
            return
        except FeishuError as exc:
            self.send_json(502, {'ok': False, 'error': scrub(exc, 240), 'code': exc.code})
            return
        self.send_json(200, result)
