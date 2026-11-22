"""Outbound integrations of the board (notification channels such as Feishu).

Design: docs/design/feishu-channel.md. :mod:`tatai.integrations.channel` is the provider-neutral
interface; :mod:`tatai.integrations.feishu` is its first implementation. Importing this package
never needs an optional dependency.
"""

from .channel import (Action, ActionReply, ChannelStatus, Delivery, Notice, NotificationChannel,
                      NOTICE_KINDS)

__all__ = ['Action', 'ActionReply', 'ChannelStatus', 'Delivery', 'Notice', 'NotificationChannel',
           'NOTICE_KINDS']
