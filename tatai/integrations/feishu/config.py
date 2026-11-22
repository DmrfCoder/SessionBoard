"""Feishu channel configuration: data structure and validation only.

Where it is stored is the integration task's decision (design doc, "令牌缓存与安全"). The secret is
held in :class:`Secret` so ``repr``, ``str`` and f-strings of the config never show it.
"""

from dataclasses import dataclass, field
import ipaddress
import re
from typing import Optional
from urllib.parse import urlsplit

from .errors import FeishuConfigError, register_secret

# Open platform and OAuth hosts per brand (official SDK: lark_oapi/core/const.py).
DOMAINS = {
    'feishu': {'open': 'https://open.feishu.cn', 'accounts': 'https://accounts.feishu.cn',
               'console': 'https://open.feishu.cn/app'},
    'lark': {'open': 'https://open.larksuite.com', 'accounts': 'https://accounts.larksuite.com',
             'console': 'https://open.larksuite.com/app'},
}

# im/v1/messages receive_id_type values (document "发送消息").
RECEIVE_ID_TYPES = ('open_id', 'union_id', 'user_id', 'email', 'chat_id')
TOKEN_APIS = ('internal', 'oauth')

_APP_ID = re.compile(r'^[A-Za-z0-9_\-]{4,64}$')
_SECRET = re.compile(r'^[\x21-\x7e]{8,256}$')
_EMAIL = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
_ID = re.compile(r'^[A-Za-z0-9_\-]{2,128}$')


class Secret:
    """A string that does not print. ``reveal()`` is the only way to read it."""

    __slots__ = ('_value',)

    def __init__(self, value):
        if isinstance(value, Secret):
            value = value.reveal()
        self._value = '' if value is None else str(value)
        register_secret(self._value)

    def reveal(self):
        return self._value

    def __bool__(self):
        return bool(self._value)

    def __eq__(self, other):
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self):
        return hash(('Secret', self._value))

    def __repr__(self):
        return "Secret('***')" if self._value else "Secret('')"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError('Secret values are not picklable')


@dataclass(frozen=True)
class Recipient:
    """Who receives notices: ``id_type`` is a ``receive_id_type`` value."""

    id_type: str
    id: str

    def validate(self):
        if self.id_type not in RECEIVE_ID_TYPES:
            raise FeishuConfigError('recipient.id_type', '接收者类型必须是 %s 之一' % '、'.join(RECEIVE_ID_TYPES))
        value = self.id or ''
        if self.id_type == 'email':
            ok = bool(_EMAIL.match(value)) and len(value) <= 254
        elif self.id_type == 'open_id':
            ok = bool(_ID.match(value)) and value.startswith('ou_')
        else:
            ok = bool(_ID.match(value))
        if not ok:
            hint = {'open_id': '，open_id 以 ou_ 开头', 'email': '，应为邮箱地址'}.get(self.id_type, '')
            raise FeishuConfigError('recipient.id', '接收者 ID 格式不对' + hint)


def _check_base(name, url):
    """Overrides must be https, except plain http to a loopback address (tests, local proxies)."""
    parts = urlsplit(url or '')
    host = parts.hostname or ''
    loopback = host == 'localhost'
    try:
        loopback = loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if parts.scheme not in ('https', 'http') or not host or (parts.scheme == 'http' and not loopback):
        raise FeishuConfigError(name, '%s 必须是 https 地址（仅回环地址允许 http）' % name)
    if parts.path not in ('', '/') or parts.query or parts.fragment or parts.username:
        raise FeishuConfigError(name, '%s 只能是协议加主机（和端口）' % name)
    return '%s://%s' % (parts.scheme, parts.netloc)


@dataclass(frozen=True)
class FeishuConfig:
    """App credentials, brand and recipient.

    ``domain`` is ``feishu`` (feishu.cn) or ``lark`` (larksuite.com). ``open_base`` and
    ``accounts_base`` override the hosts (for tests or a private deployment); leave them empty
    otherwise. ``token_api`` picks the tenant token endpoint: ``internal`` (default, what the
    official SDKs use with an App Secret) or ``oauth`` (the newer OAuth 2.0 endpoint, JWT tokens).
    """

    app_id: str
    app_secret: Secret = field(repr=False)
    recipient: Optional[Recipient] = None
    domain: str = 'feishu'
    open_base: str = ''
    accounts_base: str = ''
    token_api: str = 'internal'

    def __post_init__(self):
        object.__setattr__(self, 'app_secret', Secret(self.app_secret))
        if isinstance(self.recipient, dict):
            object.__setattr__(self, 'recipient', Recipient(self.recipient.get('id_type', ''),
                                                            self.recipient.get('id', '')))

    def __repr__(self):
        return ('FeishuConfig(app_id=%r, app_secret=%r, recipient=%r, domain=%r)'
                % (self.app_id, self.app_secret, self.recipient, self.domain))

    @property
    def open_url(self):
        return self.open_base.rstrip('/') if self.open_base else DOMAINS[self.domain]['open']

    @property
    def accounts_url(self):
        return self.accounts_base.rstrip('/') if self.accounts_base else DOMAINS[self.domain]['accounts']

    def validate(self, need_recipient=True):
        """Raise :class:`FeishuConfigError` naming the first bad field; return self when valid."""
        if not isinstance(self.app_id, str) or not _APP_ID.match(self.app_id):
            raise FeishuConfigError('app_id', 'App ID 格式不对（在开发者后台「凭证与基础信息」里复制）')
        if not _SECRET.match(self.app_secret.reveal()):
            raise FeishuConfigError('app_secret', 'App Secret 为空或格式不对')
        if self.domain not in DOMAINS:
            raise FeishuConfigError('domain', '域名只能是 feishu（飞书）或 lark（Lark 海外版）')
        if self.token_api not in TOKEN_APIS:
            raise FeishuConfigError('token_api', 'token_api 只能是 internal 或 oauth')
        if self.open_base:
            _check_base('open_base', self.open_base)
        if self.accounts_base:
            _check_base('accounts_base', self.accounts_base)
        if self.recipient is not None:
            self.recipient.validate()
        elif need_recipient:
            raise FeishuConfigError('recipient', '还没有设置接收通知的人或群')
        return self

    @classmethod
    def from_mapping(cls, data):
        """Build from a plain dict (settings form, JSON file). Does not validate."""
        data = dict(data or {})
        recipient = data.get('recipient')
        return cls(app_id=str(data.get('app_id') or '').strip(),
                   app_secret=Secret(str(data.get('app_secret') or '').strip()),
                   recipient=Recipient(str(recipient.get('id_type') or ''), str(recipient.get('id') or '').strip())
                   if isinstance(recipient, dict) else None,
                   domain=str(data.get('domain') or 'feishu'),
                   open_base=str(data.get('open_base') or ''),
                   accounts_base=str(data.get('accounts_base') or ''),
                   token_api=str(data.get('token_api') or 'internal'))

    def public_dict(self):
        """For the settings page: everything except the secret (only whether one is set)."""
        return {'app_id': self.app_id, 'app_secret_set': bool(self.app_secret), 'domain': self.domain,
                'recipient': ({'id_type': self.recipient.id_type, 'id': self.recipient.id}
                              if self.recipient else None),
                'token_api': self.token_api}
