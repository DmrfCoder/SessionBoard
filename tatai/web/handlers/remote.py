"""HTTP handlers for remote-access settings, pairing confirmation, paired devices and relay lifecycle.

Permission boundary:
- All ``/api/remote/*`` endpoints require a local principal (``principal.is_local == True``); remote
  devices receive ``403`` so they cannot change remote settings, create QR codes, revoke other devices
  or reset the computer's identity.
- The single documented exception (relay-protocol.md 11.6, decisions.md D6) is pairing confirmation:
  an already authenticated ``remote_device`` principal may read ``GET /api/remote/pairing/requests``
  and confirm or reject a specific ``attempt_id`` via
  ``POST /api/remote/pairing/requests/<attempt_id>/confirm`` or ``/reject``.
- Pairing links contain a one-time secret and are NEVER written to any log.
"""

import json
import os

from tatai import paths
from tatai.remote.backend import available as crypto_available
from tatai.remote.constants import ID_SIZE, PAIRING_TTL_SECONDS
from tatai.remote.device_store import DEVICES_FILE, PersistentDeviceRegistry
from tatai.remote.errors import CryptoUnavailable
from tatai.remote.identity_store import IdentityStore
from tatai.remote.ids import agent_id_for
from tatai.remote.service import RelayUnavailable
from tatai.remote.storage import StorageError, relay_directory
from tatai.remote.wire import b64url_decode, b64url_encode, encode_name


def _validate_device_name(value):
    if not isinstance(value, str):
        raise ValueError('设备名称必须是字符串')
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in value):
        raise ValueError('设备名称不能包含控制字符')
    cleaned = value.strip()
    try:
        encode_name(cleaned)
    except ValueError:
        raise ValueError('设备名称长度必须在 1–96 字节之间') from None
    return cleaned


def _decode_device_id(device_id):
    try:
        return b64url_decode(device_id, ID_SIZE)
    except ValueError:
        raise ValueError('设备标识格式无效') from None


class RemoteHandlers:
    """Mixin on Handler implementing the ``/api/remote/*`` management and pairing API."""

    def _require_local_remote_admin(self):
        if not self.current_principal().is_local:
            self.send_json(403, {'error': 'forbidden', 'message': '远程访问管理接口仅允许本机操作'})
            return False
        return True

    def _require_pairing_approver(self):
        principal = self.current_principal()
        if principal.is_local:
            return True
        if principal.authenticated and principal.kind == 'remote_device':
            return True
        self.send_json(403, {'error': 'forbidden', 'message': '仅本机或已配对设备可以确认配对请求'})
        return False

    def _read_required_remote_json(self, limit=8192):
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

    def _read_optional_remote_json(self, limit=1024):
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

    def _running_relay(self):
        service = self.server.relay_service()
        if service is not None and service.running:
            return service
        return None

    def _unavailable_message(self):
        snap = self.server.remote_status()
        return snap.get('message') or '远程访问未启用'

    # ----- status & settings -------------------------------------------------------------------------------

    def handle_remote_status(self):
        if not self._require_local_remote_admin():
            return
        self.send_json(200, self.server.remote_status())

    def handle_remote_settings_get(self):
        if not self._require_local_remote_admin():
            return
        try:
            settings = self.server.relay_settings()
        except StorageError as exc:
            self.send_json(503, {'error': str(exc)})
            return
        except ValueError as exc:
            self.send_json(500, {'error': str(exc)})
            return
        self.send_json(200, settings)

    def handle_remote_settings_put(self):
        if not self._require_local_remote_admin():
            return
        try:
            payload = self._read_required_remote_json(8192)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        try:
            self.server.configure_relay(payload, persist=True)
            saved = self.server.relay_settings()
        except ValueError as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        except StorageError as exc:
            self.send_json(503, {'error': str(exc)[:300]})
            return
        self.send_json(200, {'ok': True, 'settings': saved, 'status': self.server.remote_status()})

    # ----- pairing QR offer --------------------------------------------------------------------------------

    def handle_remote_pairing_get(self):
        if not self._require_local_remote_admin():
            return
        service = self._running_relay()
        if service is None:
            self.send_json(200, {'active': False, 'expires_in': None, 'pairing': None})
            return
        try:
            current = service.current_pairing()
        except (RelayUnavailable, RuntimeError):
            current = None
        self.send_json(200, {
            'active': current is not None,
            'expires_in': current['expires_in'] if current is not None else None,
            'pairing': current,
        })

    def handle_remote_pairing_create(self):
        if not self._require_local_remote_admin():
            return
        try:
            self._read_optional_remote_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        service = self._running_relay()
        if service is None:
            status = self.server.remote_status()
            self.send_json(503, {
                'error': status.get('message') or '远程访问未启用',
                'state': status.get('state'),
                'reason': status.get('reason'),
            })
            return
        snap = service.status()
        if snap.get('state') != 'online':
            self.send_json(503, {
                'error': snap.get('message') or '尚未连接到中继服务，请等待连接就绪后再生成配对二维码',
                'state': snap.get('state'),
                'reason': snap.get('reason'),
            })
            return
        try:
            # Never log pairing_url: it carries the one-time pairing secret.
            pairing_url = service.create_pairing_link()
            current = service.current_pairing()
        except RelayUnavailable as exc:
            self.send_json(503, {'error': str(exc)})
            return
        except RuntimeError:
            self.send_json(503, {'error': '远程连接器暂不可用，请稍后再试'})
            return
        expires_in = current['expires_in'] if current is not None else PAIRING_TTL_SECONDS
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, 'pairing_url': pairing_url, 'expires_in': expires_in})

    def handle_remote_pairing_cancel(self):
        if not self._require_local_remote_admin():
            return
        try:
            self._read_optional_remote_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        service = self._running_relay()
        if service is not None:
            try:
                service.cancel_pairing()
            except (RelayUnavailable, RuntimeError):
                pass
            self.server.bump_event_seq()
        self.send_json(200, {'ok': True})

    # ----- pairing confirmation requests (local OR paired remote device, 11.6 / D6) ------------------------

    def handle_remote_pairing_requests(self):
        if not self._require_pairing_approver():
            return
        service = self._running_relay()
        if service is None:
            self.send_json(200, {'requests': []})
            return
        try:
            requests = service.pending_pairings()
        except (RelayUnavailable, RuntimeError):
            requests = []
        self.send_json(200, {'requests': requests})

    def handle_remote_pairing_confirm(self, attempt_id):
        if not self._require_pairing_approver():
            return
        try:
            self._read_optional_remote_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        service = self._running_relay()
        if service is None:
            self.send_json(503, {'error': self._unavailable_message()})
            return
        try:
            confirmed = service.confirm_pairing(attempt_id)
        except RelayUnavailable as exc:
            self.send_json(503, {'error': str(exc)})
            return
        except RuntimeError:
            self.send_json(503, {'error': '远程连接器暂不可用，请稍后再试'})
            return
        if not confirmed:
            self.send_json(409, {'error': '该配对请求不存在、已过期或已被处理'})
            return
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, 'attempt_id': attempt_id, 'confirmed': True})

    def handle_remote_pairing_reject(self, attempt_id):
        if not self._require_pairing_approver():
            return
        try:
            self._read_optional_remote_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        service = self._running_relay()
        if service is None:
            self.send_json(503, {'error': self._unavailable_message()})
            return
        try:
            rejected = service.reject_pairing(attempt_id)
        except RelayUnavailable as exc:
            self.send_json(503, {'error': str(exc)})
            return
        except RuntimeError:
            self.send_json(503, {'error': '远程连接器暂不可用，请稍后再试'})
            return
        if not rejected:
            self.send_json(409, {'error': '该配对请求不存在、已过期或已被处理'})
            return
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, 'attempt_id': attempt_id, 'rejected': True})

    # ----- paired device management (local only) -----------------------------------------------------------

    def _offline_registry_if_exists(self):
        devices_path = os.path.join(relay_directory(paths.DATA_DIR), DEVICES_FILE)
        if not os.path.lexists(devices_path):
            return None
        return PersistentDeviceRegistry(paths.DATA_DIR).load()

    def handle_remote_devices_list(self):
        if not self._require_local_remote_admin():
            return
        service = self._running_relay()
        if service is not None:
            try:
                devices = service.list_devices()
            except RelayUnavailable as exc:
                self.send_json(503, {'error': str(exc)})
                return
            except RuntimeError:
                self.send_json(503, {'error': '远程连接器暂不可用，请稍后再试'})
                return
            self.send_json(200, {'devices': devices})
            return
        try:
            registry = self._offline_registry_if_exists()
        except StorageError as exc:
            self.send_json(503, {'error': str(exc)})
            return
        devices = []
        if registry is not None:
            devices = [
                {
                    'device_id': b64url_encode(r.device_id),
                    'name': r.name,
                    'paired_at': r.paired_at,
                    'last_seen': r.last_seen,
                    'online': False,
                }
                for r in registry.list()
            ]
        self.send_json(200, {'devices': devices})

    def handle_remote_device_rename(self, device_id):
        if not self._require_local_remote_admin():
            return
        try:
            payload = self._read_required_remote_json(1024)
            raw_id = _decode_device_id(device_id)
            name = _validate_device_name(payload.get('name'))
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        service = self._running_relay()
        if service is not None:
            try:
                updated = service.rename_device(device_id, name)
            except ValueError as exc:
                self.send_json(400, {'error': str(exc)[:300]})
                return
            except RelayUnavailable as exc:
                self.send_json(503, {'error': str(exc)})
                return
            except RuntimeError:
                self.send_json(503, {'error': '远程连接器暂不可用，请稍后再试'})
                return
        else:
            try:
                registry = self._offline_registry_if_exists()
            except StorageError as exc:
                self.send_json(503, {'error': str(exc)})
                return
            updated = registry.rename(raw_id, name) if registry is not None else False
        if not updated:
            self.send_json(404, {'error': '未找到该已配对设备'})
            return
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, 'device_id': device_id, 'name': name})

    def handle_remote_device_revoke(self, device_id):
        if not self._require_local_remote_admin():
            return
        try:
            self._read_optional_remote_json(1024)
            raw_id = _decode_device_id(device_id)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        service = self._running_relay()
        if service is not None:
            try:
                removed = service.revoke_device(device_id)
            except ValueError as exc:
                self.send_json(400, {'error': str(exc)[:300]})
                return
            except RelayUnavailable as exc:
                self.send_json(503, {'error': str(exc)})
                return
            except RuntimeError:
                self.send_json(503, {'error': '远程连接器暂不可用，请稍后再试'})
                return
        else:
            try:
                registry = self._offline_registry_if_exists()
            except StorageError as exc:
                self.send_json(503, {'error': str(exc)})
                return
            removed = registry.remove(raw_id) if registry is not None else False
        if not removed:
            self.send_json(404, {'error': '未找到该已配对设备'})
            return
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, 'device_id': device_id, 'revoked': True})

    # ----- identity reset & reconnect (local only) ---------------------------------------------------------

    def handle_remote_identity_reset(self):
        if not self._require_local_remote_admin():
            return
        try:
            payload = self._read_required_remote_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        if payload.get('confirm') is not True:
            self.send_json(400, {'error': '重置本机身份需要显式传入 {"confirm": true} 确认'})
            return
        service = self._running_relay()
        if service is not None:
            try:
                agent_id = service.reset_identity()
            except RelayUnavailable as exc:
                self.send_json(503, {'error': str(exc)})
                return
            except StorageError as exc:
                self.send_json(503, {'error': str(exc)})
                return
            except RuntimeError:
                self.send_json(503, {'error': '远程连接器暂不可用，请稍后再试'})
                return
        else:
            if not crypto_available():
                self.send_json(503, {'error': str(CryptoUnavailable())})
                return
            try:
                identity = IdentityStore(paths.DATA_DIR).reset()
                registry = PersistentDeviceRegistry(paths.DATA_DIR).load()
                registry.clear()
                try:
                    self.server.share_store().clear()
                except Exception:
                    pass
                agent_id = b64url_encode(agent_id_for(identity.public_raw))
            except StorageError as exc:
                self.send_json(503, {'error': str(exc)})
                return
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, 'agent_id': agent_id})

    def handle_remote_reconnect(self):
        if not self._require_local_remote_admin():
            return
        try:
            self._read_optional_remote_json(1024)
        except PermissionError:
            self.send_json(403, {'error': '来源无效'})
            return
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:300]})
            return
        service = self._running_relay()
        if service is not None:
            service.reconnect_now()
            self.server.bump_event_seq()
            self.send_json(200, {'ok': True, 'status': self.server.remote_status()})
            return
        try:
            settings = self.server.relay_settings()
        except (StorageError, ValueError) as exc:
            self.send_json(503, {'error': str(exc)})
            return
        if not settings.get('enabled'):
            self.send_json(503, {'error': '远程访问未启用'})
            return
        started = self.server.start_relay()
        status = self.server.remote_status()
        if not started:
            self.send_json(503, {
                'error': status.get('message') or '无法启动远程连接器',
                'status': status,
            })
            return
        self.server.bump_event_seq()
        self.send_json(200, {'ok': True, 'status': status})
