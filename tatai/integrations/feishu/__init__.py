"""Feishu / Lark channel on a self-built app (decisions.md D9), without lark-cli.

- :mod:`.config`    App ID / Secret, brand domain, recipient; validation only.
- :mod:`.settings`  0600 O_NOFOLLOW settings file, SecretStore (Keychain + file fallback), filters.
- :mod:`.api`       open platform API: tenant token cache, send text / cards, update cards.
- :mod:`.longconn`  long connection for card callbacks (optional ``websockets``, lazy import).
- :mod:`.frame`     the protobuf frame of the long connection, standard library only.
- :mod:`.cards`     card JSON 2.0 builders (pure functions).
- :mod:`.channel`   :class:`FeishuChannel`, the NotificationChannel implementation.
- :mod:`.service`   :class:`FeishuService`, board runtime integration and two-way sync.

Design and sources: docs/design/feishu-channel.md.
"""

import logging

from .api import FeishuApiClient
from .channel import FeishuChannel, action_from_event, callback_response, render
from .config import DOMAINS, FeishuConfig, Recipient, Secret
from .errors import (FeishuApiError, FeishuAuthError, FeishuConfigError, FeishuConnectionError, FeishuError,
                     FeishuRateLimited, FeishuTransportError, FeishuUnavailable, FrameError)
from .longconn import LongConnectionClient, websockets_available
from .settings import (FeishuStorageError, FileSecretStore, KeychainSecretStore, MemorySecretStore, SecretStore,
                       default_feishu_settings, load_feishu_settings, save_feishu_settings)

# A library logger: the board decides where these lines go (they never contain credentials).
logging.getLogger('tatai.integrations.feishu').addHandler(logging.NullHandler())

__all__ = ['DOMAINS', 'FeishuApiClient', 'FeishuApiError', 'FeishuAuthError', 'FeishuChannel', 'FeishuConfig',
           'FeishuConfigError', 'FeishuConnectionError', 'FeishuError', 'FeishuRateLimited', 'FeishuStorageError',
           'FeishuTransportError', 'FeishuUnavailable', 'FileSecretStore', 'FrameError', 'KeychainSecretStore',
           'LongConnectionClient', 'MemorySecretStore', 'Recipient', 'Secret', 'SecretStore', 'action_from_event',
           'callback_response', 'default_feishu_settings', 'load_feishu_settings', 'render', 'save_feishu_settings',
           'websockets_available']
