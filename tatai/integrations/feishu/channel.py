"""Feishu as a :class:`~tatai.integrations.channel.NotificationChannel`."""

import logging

from ..channel import Action, ActionReply, ChannelStatus, Delivery, Notice, NotificationChannel
from . import cards
from .api import FeishuApiClient
from .errors import FeishuError, FeishuUnavailable, scrub
from .longconn import LongConnectionClient, websockets_available

log = logging.getLogger('tatai.integrations.feishu')

NAME = 'feishu'


def render(notice):
    """The card for a notice. ``approval`` notices carry the ticket as ``data["ticket"]``."""
    data = notice.data
    if notice.kind == 'schedule':
        return cards.schedule_card(data)
    if notice.kind == 'completion':
        return cards.completion_card(data, superseded=bool(data.get('superseded')))
    if notice.kind == 'deploy_result':
        return cards.deployment_result_card(data)
    if notice.kind == 'question':
        return cards.question_card(data)
    if notice.kind == 'approval':
        return cards.approval_card(
            data.get('ticket') or {},
            url=data.get('url'),
            host=data.get('host'),
            device=data.get('device'),
            project=data.get('project'),
            session_title=data.get('session_title'),
            model=data.get('model'),
        )
    if notice.kind == 'confirmation':
        return cards.confirmation_card(data)
    return cards.text_card(data.get('text') or '', data.get('title') or '塔台')


def callback_response(reply, render_notice=render):
    """An :class:`ActionReply` as the ``card.action.trigger`` response body."""
    if reply is None:
        return None
    body = {}
    if reply.toast:
        body['toast'] = {'type': reply.level, 'content': cards.clip(reply.toast, 60)}
    if reply.notice is not None:
        body['card'] = {'type': 'raw', 'data': render_notice(reply.notice)}
    return body or None


def action_from_event(event):
    """The board-level :class:`Action` of a ``card.action.trigger`` callback, or None."""
    header = event.get('header') if isinstance(event.get('header'), dict) else {}
    body = event.get('event') if isinstance(event.get('event'), dict) else {}
    action = body.get('action') if isinstance(body.get('action'), dict) else {}
    parsed = cards.parse_action(action.get('value'))
    if parsed is None:
        return None
    operator = body.get('operator') if isinstance(body.get('operator'), dict) else {}
    context = body.get('context') if isinstance(body.get('context'), dict) else {}
    message_id = context.get('open_message_id')
    kind, ref_id, choice = parsed
    return Action(channel=NAME, event_id=str(header.get('event_id') or ''), kind=kind, ref_id=ref_id,
                  choice=choice, operator=str(operator.get('open_id') or ''),
                  conversation=str(context.get('open_chat_id') or ''),
                  delivery=Delivery(NAME, message_id) if isinstance(message_id, str) and message_id else None)


class FeishuChannel(NotificationChannel):
    """Sends to ``config.recipient`` through the API; clicks arrive over the long connection."""

    name = NAME

    def __init__(self, config, api=None, longconn_factory=None):
        config.validate(need_recipient=True)
        self.config = config
        self.api = api or FeishuApiClient(config)
        self._custom_longconn = longconn_factory is not None
        self._longconn_factory = longconn_factory or (lambda **kw: LongConnectionClient(config, **kw))
        self.longconn = None

    def __repr__(self):
        return 'FeishuChannel(app_id=%r)' % (self.config.app_id,)

    def status(self):
        detail = {'domain': self.config.domain, 'recipient_type': self.config.recipient.id_type}
        if self.longconn is not None:
            detail['connection'] = self.longconn.status()
        actions = websockets_available()
        reason = '' if actions else FeishuUnavailable().args[0]
        if self.longconn is not None and self.longconn.state == 'failed':
            reason = '卡片按钮的长连接已停止：' + self.longconn.last_error
        return ChannelStatus(available=True, actions=actions, reason=reason, detail=detail)

    def deliver(self, notice, idempotency_key=None):
        recipient = self.config.recipient
        if notice.kind == 'text' and not notice.data.get('as_card'):
            message_id = self.api.send_text(recipient.id_type, recipient.id, notice.data.get('text') or '',
                                            idempotency_key)
        else:
            message_id = self.api.send_card(recipient.id_type, recipient.id, render(notice), idempotency_key)
        return Delivery(NAME, message_id)

    def update(self, delivery, notice):
        if delivery.channel != NAME:
            raise ValueError('delivery belongs to channel %r' % delivery.channel)
        if notice.kind == 'text' and not notice.data.get('as_card'):
            raise ValueError('a text message cannot be updated; send a card instead')
        self.api.update_card(delivery.message_id, render(notice))

    def listen(self, on_action):
        if not self._custom_longconn and not websockets_available():
            raise FeishuUnavailable()

        def on_card_action(event):
            action = action_from_event(event)
            if action is None:
                return None
            try:
                reply = on_action(action)
            except Exception as error:
                log.warning('feishu action handler failed: %s', scrub(error, 200))
                return callback_response(ActionReply('处理失败，请到看板查看', 'error'))
            return callback_response(reply if isinstance(reply, ActionReply) else None)

        self.longconn = self._longconn_factory(on_card_action=on_card_action)
        self.longconn.start()

    def close(self):
        if self.longconn is not None:
            self.longconn.stop()


def safe_deliver(channel, notice, idempotency_key=None):
    """deliver() that returns (delivery, None) or (None, user-facing error) instead of raising."""
    try:
        return channel.deliver(notice, idempotency_key), None
    except FeishuError as error:
        return None, str(error)
