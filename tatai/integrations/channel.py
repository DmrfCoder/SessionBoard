"""Provider-neutral notification channel interface (decisions.md D9).

The board core talks only to :class:`NotificationChannel`. A channel turns a :class:`Notice` (plain
structured data: a finished session, a question, an approval ticket) into whatever its provider
shows, can later replace what it showed, and, when it supports in-message buttons, reports a click
as an :class:`Action`. Adding WeCom or DingTalk means another subclass; nothing here names Feishu.

Rules every implementation follows:

- Buttons carry only opaque identifiers (a ticket or request ID and the chosen action). Whatever a
  click means is decided by the board from its own state, never from data echoed back by the
  provider.
- Credentials never appear in ``repr``, log lines or exception messages.
- ``on_action`` runs on the channel's own worker thread and must return quickly (Feishu allows
  three seconds for the whole round trip). Slow work belongs elsewhere; return an ``ActionReply``
  that says so and update the message later with :meth:`NotificationChannel.update`.
"""

import abc
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping, Optional

# completion: a session finished a turn.   question: the session waits for an answer.
# approval: the session waits for a decision on an approval ticket.
# confirmation: the session waits for requirement / checkpoint confirmation.   text: a plain message.
NOTICE_KINDS = ('completion', 'question', 'approval', 'confirmation', 'text', 'schedule', 'deploy_result')
REPLY_LEVELS = ('info', 'success', 'warning', 'error')


def _frozen(mapping):
    return MappingProxyType(dict(mapping or {}))


@dataclass(frozen=True)
class Notice:
    """What to show. ``data`` holds the kind-specific fields (see each channel's renderer)."""

    kind: str
    data: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in NOTICE_KINDS:
            raise ValueError('unknown notice kind: %r' % (self.kind,))
        object.__setattr__(self, 'data', _frozen(self.data))


@dataclass(frozen=True)
class Delivery:
    """Where a notice went: enough to update it later. Safe to persist."""

    channel: str
    message_id: str


@dataclass(frozen=True)
class Action:
    """A click on a button the channel rendered.

    ``kind`` is ``question`` or ``approval``; ``ref_id`` is the request or ticket ID; ``choice`` is
    the option ID (question) or decision (approval). ``operator`` and ``conversation`` are the
    provider's opaque IDs of who clicked and where, for the caller's own authorization check.
    """

    channel: str
    event_id: str
    kind: str
    ref_id: str
    choice: str
    operator: str = ''
    conversation: str = ''
    delivery: Optional[Delivery] = None


@dataclass(frozen=True)
class ActionReply:
    """The answer to a click: a short toast and, optionally, what the message becomes now."""

    toast: str = ''
    level: str = 'info'
    notice: Optional[Notice] = None

    def __post_init__(self):
        if self.level not in REPLY_LEVELS:
            raise ValueError('unknown reply level: %r' % (self.level,))


@dataclass(frozen=True)
class ChannelStatus:
    """For the settings page and health panel. ``reason`` is user-facing Chinese text."""

    available: bool
    actions: bool
    reason: str = ''
    detail: Mapping[str, Any] = field(default_factory=dict)


ActionHandler = Callable[[Action], Optional[ActionReply]]


class NotificationChannel(abc.ABC):
    """One way of reaching the person: send notices, update them, receive button clicks."""

    #: Stable identifier, stored in :class:`Delivery` (``feishu``, later ``wecom`` ...).
    name = ''

    @abc.abstractmethod
    def status(self) -> ChannelStatus:
        """Whether sending and receiving actions can work right now, without network calls."""

    @abc.abstractmethod
    def deliver(self, notice: Notice, idempotency_key: Optional[str] = None) -> Delivery:
        """Send ``notice`` to the configured recipient. The same key never sends twice."""

    @abc.abstractmethod
    def update(self, delivery: Delivery, notice: Notice) -> None:
        """Replace what an earlier delivery shows (for example its handled form)."""

    def listen(self, on_action: ActionHandler) -> None:
        """Start receiving clicks in the background. Channels without buttons need not override."""
        raise NotImplementedError('%s does not support in-message actions' % (self.name or 'channel'))

    def close(self) -> None:
        """Stop background work. Safe to call more than once."""
