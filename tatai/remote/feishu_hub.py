"""Shared multi-tenant Feishu Bot Gateway hosted on the Tower Relay Server.

Keeps ``App ID`` and ``App Secret`` strictly on the relay server, maintains the single official Feishu
WebSocket long connection (receiving both ``im.message.receive_v1`` for 6-digit binding codes and
``card.action.trigger`` for interactive approval/question cards), binds each authenticated desktop
``agent_id`` to its owner's Feishu ``open_id``, and enforces strict per-agent message isolation.
"""

import asyncio
from collections import OrderedDict
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time

from tatai.integrations.feishu import cards
from tatai.integrations.feishu.api import FeishuApiClient
from tatai.integrations.feishu.config import FeishuConfig, Recipient, Secret
from tatai.integrations.feishu.errors import FeishuError, scrub
from tatai.integrations.feishu.longconn import LongConnectionClient

LOG = logging.getLogger('tower.relay.feishu')

BIND_CODE_TTL = 600.0
BIND_CARD_TTL = 1800.0
ACTION_WAIT_TIMEOUT = 2.2
MAX_TRACKED_MESSAGES = 4000
MAX_SEEN_MSG_EVENTS = 1024
MAX_WS_JSON_BYTES = 128 * 1024

_SIX_DIGIT_RE = re.compile(r'(?<!\d)(\d{3})\s*(\d{3})(?!\d)')
_AT_MENTION_RE = re.compile(r'@_user_\d+\s*')


def load_feishu_bot_config(path):
    """Load server-side shared Feishu bot credentials from a strict JSON file."""
    cfg_path = Path(path)
    raw = json.loads(cfg_path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('feishu bot config must be a JSON object')
    domain = str(raw.get('domain') or 'feishu').strip()
    app_id = str(raw.get('app_id') or '').strip()
    app_secret = str(raw.get('app_secret') or '').strip()
    open_base = str(raw.get('open_base') or '').strip()
    accounts_base = str(raw.get('accounts_base') or '').strip()
    bot_name = str(raw.get('bot_name') or 'Tower').strip() or 'Tower'
    config = FeishuConfig(
        app_id=app_id,
        app_secret=Secret(app_secret),
        domain=domain,
        open_base=open_base,
        accounts_base=accounts_base,
    )
    config.validate(need_recipient=False)
    return config, bot_name


def _simple_card(title, template, body_text, *, subtitle=None, button=None):
    header = {
        'title': {'tag': 'plain_text', 'content': cards.clip(title, 100)},
        'template': template,
    }
    if subtitle:
        header['subtitle'] = {'tag': 'plain_text', 'content': cards.clip(subtitle, 100)}
    elements = [
        {'tag': 'div', 'text': {'tag': 'plain_text', 'content': cards.clip(body_text, 800)}},
    ]
    if button is not None:
        elements.append({
            'tag': 'column_set',
            'flex_mode': 'flow',
            'horizontal_spacing': 'small',
            'columns': [{'tag': 'column', 'width': 'auto', 'elements': [button]}],
        })
    return {
        'schema': '2.0',
        'config': {'update_multi': True, 'summary': {'content': cards.clip(title, 60)}},
        'header': header,
        'body': {'elements': elements},
    }


def _bind_confirm_card(agent_name, bind_token):
    btn = {
        'tag': 'button',
        'type': 'primary_filled',
        'text': {'tag': 'plain_text', 'content': '确认绑定此电脑'},
        'behaviors': [{'type': 'callback', 'value': {'tt_bind': bind_token}}],
    }
    label = cards.clip(agent_name or '我的电脑', 48)
    return _simple_card(
        'Tower 飞书通知绑定确认',
        'blue',
        f'电脑端「{label}」请求绑定你的飞书账号接收会话完成通知、权限审批与模型提问卡片。\n\n确认是本人操作请点击下方按钮完成绑定。',
        subtitle=label,
        button=btn,
    )


def _bind_done_card(agent_name):
    label = cards.clip(agent_name or '我的电脑', 48)
    return _simple_card(
        'Tower 绑定成功',
        'green',
        f'已成功绑定电脑端「{label}」。\n后续任务完成通知、权限审批与模型提问卡片将直接推送到这里（发送「状态」可查看连接，发送「解绑」可解除绑定）。',
        subtitle=label,
    )


class _AgentWsHandle:
    def __init__(self, agent_id_hex, ws):
        self.agent_id_hex = agent_id_hex
        self.ws = ws
        self.send_lock = asyncio.Lock()
        self.closed = False

    async def send_json(self, obj):
        if self.closed:
            return False
        raw = json.dumps(obj, ensure_ascii=False, separators=(',', ':'))
        async with self.send_lock:
            if self.closed:
                return False
            await self.ws.send(raw)
        return True


class RelayFeishuHub:
    """Centralized shared Feishu bot controller attached to RelayServer."""

    def __init__(
        self,
        config,
        *,
        bot_name='Tower',
        state_file=None,
        api=None,
        longconn_factory=None,
        clock=time.time,
        action_timeout=ACTION_WAIT_TIMEOUT,
    ):
        self.config = config
        self.bot_name = bot_name
        self.state_file = Path(state_file) if state_file else None
        self._clock = clock
        self.action_timeout = float(action_timeout)
        self.api = api or FeishuApiClient(config)
        self._longconn_factory = longconn_factory or (
            lambda **kw: LongConnectionClient(config, **kw)
        )
        self.longconn = None
        self._loop = None

        self._lock = threading.RLock()
        self._bindings = {}           # agent_id_hex -> {'open_id', 'bound_at', 'agent_name'}
        self._messages = OrderedDict()  # message_id -> {'agent_id', 'open_id', 'at'}
        self._pending_codes = {}      # 6-digit str -> {'agent_id', 'agent_name', 'expires_at'}
        self._pending_cards = {}      # token -> {'agent_id', 'agent_name', 'expected_open_id', 'expires_at'}
        self._seen_msg_events = OrderedDict()
        self._agents = {}             # agent_id_hex -> _AgentWsHandle
        self._pending_actions = {}    # req_id -> (threading.Event, list_box)

        self._load_state()

    def _load_state(self):
        if not self.state_file or not self.state_file.is_file():
            return
        try:
            doc = json.loads(self.state_file.read_text(encoding='utf-8'))
            if not isinstance(doc, dict):
                return
            for aid, item in (doc.get('bindings') or {}).items():
                if (isinstance(aid, str) and len(aid) == 64 and isinstance(item, dict)
                        and isinstance(item.get('open_id'), str) and item['open_id'].startswith('ou_')):
                    self._bindings[aid] = {
                        'open_id': item['open_id'],
                        'bound_at': float(item.get('bound_at') or 0.0),
                        'agent_name': str(item.get('agent_name') or '我的电脑')[:64],
                    }
            for mid, item in (doc.get('messages') or {}).items():
                if (isinstance(mid, str) and mid and isinstance(item, dict)
                        and isinstance(item.get('agent_id'), str) and isinstance(item.get('open_id'), str)):
                    self._messages[mid] = {
                        'agent_id': item['agent_id'],
                        'open_id': item['open_id'],
                        'at': float(item.get('at') or 0.0),
                    }
            while len(self._messages) > MAX_TRACKED_MESSAGES:
                self._messages.popitem(last=False)
        except Exception:
            LOG.warning('failed to read feishu hub state file; starting fresh')

    def _save_state(self):
        if not self.state_file:
            return
        with self._lock:
            while len(self._messages) > MAX_TRACKED_MESSAGES:
                self._messages.popitem(last=False)
            payload = {
                'version': 1,
                'bindings': dict(self._bindings),
                'messages': dict(self._messages),
            }
        try:
            self.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix('.tmp')
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write('\n')
            os.replace(tmp, self.state_file)
        except Exception:
            LOG.warning('failed to persist feishu hub state file')

    def start(self, loop=None):
        self._loop = loop or asyncio.get_running_loop()
        if self.longconn is None:
            self.longconn = self._longconn_factory(
                on_card_action=self._on_feishu_card_action,
                on_event=self._on_feishu_event,
                on_state=self._on_longconn_state,
            )
            self.longconn.start()
        return self

    async def stop(self):
        lc = self.longconn
        self.longconn = None
        if lc is not None:
            await asyncio.to_thread(lc.stop, 3.0)
        with self._lock:
            handles = list(self._agents.values())
            self._agents.clear()
        for h in handles:
            h.closed = True
            try:
                await h.ws.close()
            except Exception:
                pass

    def public_health(self):
        lc = self.longconn
        with self._lock:
            bound_count = len(self._bindings)
            online_count = len(self._agents)
        return {
            'enabled': True,
            'bot_name': self.bot_name,
            'longconn_state': lc.state if lc is not None else 'idle',
            'bound_agents': bound_count,
            'online_feishu_agents': online_count,
        }

    def _on_longconn_state(self, state, error):
        if error:
            LOG.warning('feishu hub longconn state=%s error=%s', state, error)
        else:
            LOG.info('feishu hub longconn state=%s', state)
        self._broadcast_bot_state(state, error)

    def _broadcast_bot_state(self, state, error=''):
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            handles = list(self._agents.values())
        msg = {
            'type': 'bot_state',
            'longconn_state': state,
            'last_error': scrub(error, 160) if error else '',
        }
        for h in handles:
            asyncio.run_coroutine_threadsafe(h.send_json(msg), loop)

    def _bound_device_count_for_open_id_locked(self, open_id):
        if not open_id:
            return 0
        return sum(1 for info in self._bindings.values() if info.get('open_id') == open_id)

    def _notify_agent_binding(self, agent_id_hex):
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with self._lock:
            handle = self._agents.get(agent_id_hex)
            binding = dict(self._bindings[agent_id_hex]) if agent_id_hex in self._bindings else None
            device_count = (
                self._bound_device_count_for_open_id_locked(binding['open_id'])
                if binding else 0
            )
        if handle is None:
            return
        msg = {
            'type': 'binding_updated',
            'bound': binding is not None,
            'open_id': binding['open_id'] if binding else '',
            'bound_at': binding['bound_at'] if binding else None,
            'agent_name': binding.get('agent_name') if binding else '',
            'bound_device_count': device_count,
        }
        asyncio.run_coroutine_threadsafe(handle.send_json(msg), loop)

    def _notify_open_id_bindings(self, open_id, *, extra_agent_ids=()):
        if not open_id and not extra_agent_ids:
            return
        with self._lock:
            targets = set(extra_agent_ids)
            if open_id:
                for aid, info in self._bindings.items():
                    if info.get('open_id') == open_id:
                        targets.add(aid)
        for aid in targets:
            self._notify_agent_binding(aid)

    def _complete_binding(self, agent_id_hex, open_id, agent_name='我的电脑'):
        now = self._clock()
        clean_name = cards.clip(agent_name or '我的电脑', 48) or '我的电脑'
        with self._lock:
            prev_open_id = (self._bindings.get(agent_id_hex) or {}).get('open_id') or ''
            self._bindings[agent_id_hex] = {
                'open_id': open_id,
                'bound_at': now,
                'agent_name': clean_name,
            }
            for code, info in list(self._pending_codes.items()):
                if info['agent_id'] == agent_id_hex or info['expires_at'] <= now:
                    self._pending_codes.pop(code, None)
            for tok, info in list(self._pending_cards.items()):
                if info['agent_id'] == agent_id_hex or info['expires_at'] <= now:
                    self._pending_cards.pop(tok, None)
        self._save_state()
        self._notify_open_id_bindings(open_id, extra_agent_ids=(agent_id_hex,))
        if prev_open_id and prev_open_id != open_id:
            self._notify_open_id_bindings(prev_open_id)
        return clean_name

    # -- Feishu inbound events (worker threads of LongConnectionClient) ------------------------

    def _on_feishu_event(self, event_type, event):
        if event_type != 'im.message.receive_v1' or not isinstance(event, dict):
            return
        header = event.get('header') if isinstance(event.get('header'), dict) else {}
        event_id = str(header.get('event_id') or '')
        if event_id:
            with self._lock:
                if event_id in self._seen_msg_events:
                    return
                self._seen_msg_events[event_id] = True
                while len(self._seen_msg_events) > MAX_SEEN_MSG_EVENTS:
                    self._seen_msg_events.popitem(last=False)

        body = event.get('event') if isinstance(event.get('event'), dict) else {}
        sender = body.get('sender') if isinstance(body.get('sender'), dict) else {}
        if sender.get('sender_type') == 'app':
            return
        sender_id = sender.get('sender_id') if isinstance(sender.get('sender_id'), dict) else {}
        open_id = str(sender_id.get('open_id') or '').strip()
        if not open_id.startswith('ou_'):
            return

        message = body.get('message') if isinstance(body.get('message'), dict) else {}
        msg_type = str(message.get('message_type') or '')
        raw_content = str(message.get('content') or '')
        text = ''
        if msg_type == 'text' and raw_content:
            try:
                parsed = json.loads(raw_content)
                if isinstance(parsed, dict):
                    text = str(parsed.get('text') or '')
            except ValueError:
                text = ''
        text = _AT_MENTION_RE.sub('', text).strip()
        if not text:
            return

        lower = text.lower()
        code_match = _SIX_DIGIT_RE.search(text)
        if code_match:
            code = code_match.group(1) + code_match.group(2)
            now = self._clock()
            matched_entry = None
            with self._lock:
                entry = self._pending_codes.get(code)
                if entry and entry['expires_at'] > now:
                    matched_entry = dict(entry)
                    self._pending_codes.pop(code, None)
            if matched_entry is not None:
                label = self._complete_binding(
                    matched_entry['agent_id'],
                    open_id,
                    matched_entry.get('agent_name') or '我的电脑',
                )
                self._safe_reply_card(open_id, _bind_done_card(label))
            else:
                self._safe_reply_card(
                    open_id,
                    _simple_card(
                        '绑定码无效或已过期',
                        'orange',
                        '该 6 位绑定码不存在或已超过 10 分钟有效期。\n请在电脑端打开 Tower → 左上角「设置 → 通知与集成（飞书）」，点击「生成 6 位绑定码」后重新发送。',
                    ),
                )
            return

        if lower in ('解绑', '解除绑定', 'unbind', '/unbind'):
            removed = []
            with self._lock:
                for aid, info in list(self._bindings.items()):
                    if info.get('open_id') == open_id:
                        self._bindings.pop(aid, None)
                        removed.append(aid)
            if removed:
                self._save_state()
                for aid in removed:
                    self._notify_agent_binding(aid)
                self._safe_reply_card(
                    open_id,
                    _simple_card('已解除绑定', 'grey', f'已解除 {len(removed)} 台 Tower 电脑的飞书通知绑定。'),
                )
            else:
                self._safe_reply_card(
                    open_id,
                    _simple_card('当前未绑定', 'grey', '你的飞书账号当前没有绑定的 Tower 电脑。'),
                )
            return

        if lower in ('状态', 'status', '/status'):
            with self._lock:
                mine = [
                    (aid, info, aid in self._agents)
                    for aid, info in self._bindings.items()
                    if info.get('open_id') == open_id
                ]
            if not mine:
                self._safe_reply_card(
                    open_id,
                    _simple_card(
                        '当前未绑定 Tower 看板',
                        'blue',
                        '请在电脑端打开 Tower → 设置 → 通知与集成（飞书），点击「生成 6 位绑定码」并发送到这里即可完成绑定。',
                    ),
                )
            else:
                lines = [
                    f"• {info.get('agent_name') or '我的电脑'}（{'在线' if online else '离线'}）"
                    for _, info, online in mine
                ]
                self._safe_reply_card(
                    open_id,
                    _simple_card(
                        f'已绑定 {len(mine)} 台 Tower 电脑',
                        'green',
                        '\n'.join(lines) + '\n\n如需解除绑定，可发送「解绑」。',
                    ),
                )
            return

        self._safe_reply_card(
            open_id,
            _simple_card(
                'Tower 飞书通知助手',
                'blue',
                '绑定步骤：\n1. 在电脑打开 Tower → 设置 → 通知与集成（飞书）\n2. 点击「生成 6 位绑定码」，将 6 位数字直接发送到这里即可绑定\n\n常用指令：发送「状态」查看已绑定电脑，发送「解绑」解除绑定。',
            ),
        )

    def _safe_reply_card(self, open_id, card):
        try:
            self.api.send_card('open_id', open_id, card)
        except Exception as exc:
            LOG.warning('feishu hub reply card failed: %s', scrub(exc, 160))

    def _on_feishu_card_action(self, event):
        if not isinstance(event, dict):
            return None
        body = event.get('event') if isinstance(event.get('event'), dict) else {}
        action = body.get('action') if isinstance(body.get('action'), dict) else {}
        value = action.get('value')
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                value = None
        operator = body.get('operator') if isinstance(body.get('operator'), dict) else {}
        operator_open_id = str(operator.get('open_id') or '').strip()
        context = body.get('context') if isinstance(body.get('context'), dict) else {}
        message_id = str(context.get('open_message_id') or '').strip()

        # 1. Shared-bot email / open_id confirmation card
        if isinstance(value, dict) and isinstance(value.get('tt_bind'), str):
            tok = value['tt_bind']
            now = self._clock()
            with self._lock:
                entry = self._pending_cards.get(tok)
                if entry and entry['expires_at'] > now:
                    expected = entry.get('expected_open_id') or ''
                    if expected and operator_open_id != expected:
                        return {'toast': {'type': 'error', 'content': '当前飞书账号与指定的 open_id 不一致'}}
                    self._pending_cards.pop(tok, None)
                else:
                    entry = None
            if entry is None or not operator_open_id.startswith('ou_'):
                return {'toast': {'type': 'warning', 'content': '该绑定确认卡已过期，请在电脑端重新发送'}}
            label = self._complete_binding(entry['agent_id'], operator_open_id, entry.get('agent_name') or '我的电脑')
            return {
                'toast': {'type': 'success', 'content': '已成功绑定 Tower 看板'},
                'card': {'type': 'raw', 'data': _bind_done_card(label)},
            }

        # 2. Regular session approval / question / test card routed back to owning desktop agent
        with self._lock:
            owner = dict(self._messages[message_id]) if message_id in self._messages else None
        if owner is None:
            return {'toast': {'type': 'warning', 'content': '卡片记录已过期，请打开网页看板处理'}}
        if operator_open_id != owner['open_id']:
            return {'toast': {'type': 'error', 'content': '仅绑定该看板的本人可操作此卡片'}}

        agent_id_hex = owner['agent_id']
        loop = self._loop
        with self._lock:
            handle = self._agents.get(agent_id_hex)
        if handle is None or loop is None or loop.is_closed():
            return {'toast': {'type': 'warning', 'content': '你的电脑当前未在线，请稍后重试或打开网页看板处理'}}

        req_id = 'act_' + secrets.token_hex(8)
        done_ev = threading.Event()
        box = []
        with self._lock:
            self._pending_actions[req_id] = (done_ev, box)
        try:
            fut = asyncio.run_coroutine_threadsafe(
                handle.send_json({'type': 'card_action', 'req_id': req_id, 'event': event}),
                loop,
            )
            try:
                sent = fut.result(timeout=1.0)
            except Exception:
                sent = False
            if not sent:
                return {'toast': {'type': 'warning', 'content': '无法连接电脑端，请稍后重试'}}
            if done_ev.wait(timeout=self.action_timeout) and box:
                resp = box[0]
                return resp if isinstance(resp, dict) and resp else None
            return {'toast': {'type': 'info', 'content': '已收到操作，正在同步至电脑端'}}
        finally:
            with self._lock:
                self._pending_actions.pop(req_id, None)

    # -- Authenticated Agent WebSocket (/v1/feishu-agent) --------------------------------------

    def _ready_snapshot(self, agent_id_hex):
        now = self._clock()
        lc = self.longconn
        with self._lock:
            binding = dict(self._bindings[agent_id_hex]) if agent_id_hex in self._bindings else None
            device_count = (
                self._bound_device_count_for_open_id_locked(binding['open_id'])
                if binding else 0
            )
            pending_code = None
            code_expires_at = None
            for code, info in self._pending_codes.items():
                if info['agent_id'] == agent_id_hex and info['expires_at'] > now:
                    pending_code = code
                    code_expires_at = info['expires_at']
                    break
        return {
            'type': 'ready',
            'bot_available': True,
            'bot_name': self.bot_name,
            'longconn_state': lc.state if lc is not None else 'idle',
            'last_error': scrub(lc.last_error, 160) if (lc is not None and lc.last_error) else '',
            'bound': binding is not None,
            'open_id': binding['open_id'] if binding else '',
            'bound_at': binding['bound_at'] if binding else None,
            'agent_name': binding.get('agent_name') if binding else '',
            'bound_device_count': device_count,
            'pending_code': pending_code,
            'code_expires_at': code_expires_at,
        }

    def _generate_bind_code(self, agent_id_hex, agent_name):
        now = self._clock()
        clean_name = cards.clip(agent_name or '我的电脑', 48) or '我的电脑'
        with self._lock:
            for old_code, info in list(self._pending_codes.items()):
                if info['agent_id'] == agent_id_hex or info['expires_at'] <= now:
                    self._pending_codes.pop(old_code, None)
            for _ in range(32):
                code = f'{secrets.randbelow(900000) + 100000:06d}'
                if code not in self._pending_codes:
                    break
            expires_at = now + BIND_CODE_TTL
            self._pending_codes[code] = {
                'agent_id': agent_id_hex,
                'agent_name': clean_name,
                'expires_at': expires_at,
            }
        return code, expires_at

    async def handle_agent_ws(self, ws, agent_id_bytes):
        agent_id_hex = bytes(agent_id_bytes).hex()
        handle = _AgentWsHandle(agent_id_hex, ws)
        with self._lock:
            prev = self._agents.get(agent_id_hex)
            self._agents[agent_id_hex] = handle
        if prev is not None:
            prev.closed = True
            try:
                await prev.ws.close()
            except Exception:
                pass

        try:
            await handle.send_json(self._ready_snapshot(agent_id_hex))
            async for raw in ws:
                if not isinstance(raw, str) or len(raw.encode('utf-8')) > MAX_WS_JSON_BYTES:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get('type')
                req_id = str(msg.get('req_id') or '')

                if mtype == 'ping':
                    await handle.send_json({'type': 'pong', 'ts': msg.get('ts')})
                elif mtype == 'card_action_reply':
                    with self._lock:
                        waiter = self._pending_actions.get(req_id)
                    if waiter is not None:
                        waiter[1].append(msg.get('response'))
                        waiter[0].set()
                elif mtype == 'request_bind_code':
                    code, exp = self._generate_bind_code(agent_id_hex, str(msg.get('agent_name') or ''))
                    await handle.send_json({
                        'type': 'reply',
                        'req_id': req_id,
                        'ok': True,
                        'code': code,
                        'expires_at': exp,
                        'bot_name': self.bot_name,
                    })
                elif mtype == 'bind_by_identifier':
                    reply = await asyncio.to_thread(
                        self._do_bind_by_identifier,
                        agent_id_hex,
                        str(msg.get('id_type') or ''),
                        str(msg.get('id') or ''),
                        str(msg.get('agent_name') or ''),
                    )
                    reply.update({'type': 'reply', 'req_id': req_id})
                    await handle.send_json(reply)
                elif mtype == 'unbind':
                    with self._lock:
                        old_binding = self._bindings.pop(agent_id_hex, None)
                    if old_binding is not None:
                        self._save_state()
                    await handle.send_json({'type': 'reply', 'req_id': req_id, 'ok': True, 'bound': False})
                    self._notify_open_id_bindings(
                        (old_binding or {}).get('open_id') or '',
                        extra_agent_ids=(agent_id_hex,),
                    )
                elif mtype == 'update_agent_name':
                    clean_name = cards.clip(str(msg.get('agent_name') or ''), 48)
                    changed_name = False
                    if clean_name:
                        with self._lock:
                            b = self._bindings.get(agent_id_hex)
                            if isinstance(b, dict) and b.get('agent_name') != clean_name:
                                b['agent_name'] = clean_name
                                changed_name = True
                    if changed_name:
                        self._save_state()
                    if req_id:
                        await handle.send_json({'type': 'reply', 'req_id': req_id, 'ok': True})
                elif mtype == 'send_message':
                    reply = await asyncio.to_thread(self._do_send_message, agent_id_hex, msg)
                    reply.update({'type': 'reply', 'req_id': req_id})
                    await handle.send_json(reply)
                elif mtype == 'update_card':
                    reply = await asyncio.to_thread(self._do_update_card, agent_id_hex, msg)
                    reply.update({'type': 'reply', 'req_id': req_id})
                    await handle.send_json(reply)
        finally:
            handle.closed = True
            with self._lock:
                if self._agents.get(agent_id_hex) is handle:
                    self._agents.pop(agent_id_hex, None)

    def _do_bind_by_identifier(self, agent_id_hex, id_type, target_id, agent_name):
        id_type = id_type.strip()
        target_id = target_id.strip()
        if id_type not in ('email', 'open_id'):
            return {'ok': False, 'error': '仅支持填写飞书邮箱（email）或个人 open_id'}
        try:
            Recipient(id_type, target_id).validate()
        except Exception as exc:
            return {'ok': False, 'error': scrub(exc, 160)}
        tok = secrets.token_urlsafe(18)
        clean_name = cards.clip(agent_name or '我的电脑', 48) or '我的电脑'
        now = self._clock()
        with self._lock:
            self._pending_cards[tok] = {
                'agent_id': agent_id_hex,
                'agent_name': clean_name,
                'expected_open_id': target_id if id_type == 'open_id' else '',
                'expires_at': now + BIND_CARD_TTL,
            }
        try:
            mid = self.api.send_card(id_type, target_id, _bind_confirm_card(clean_name, tok))
            return {'ok': True, 'message_id': mid}
        except FeishuError as exc:
            with self._lock:
                self._pending_cards.pop(tok, None)
            return {'ok': False, 'error': scrub(exc, 200)}

    def _do_send_message(self, agent_id_hex, msg):
        with self._lock:
            binding = dict(self._bindings[agent_id_hex]) if agent_id_hex in self._bindings else None
        if binding is None:
            return {'ok': False, 'error': '当前电脑尚未绑定飞书账号，请先在设置中完成绑定'}
        open_id = binding['open_id']
        msg_type = msg.get('msg_type')
        idem = msg.get('idempotency_key')
        try:
            if msg_type == 'text':
                mid = self.api.send_text('open_id', open_id, str(msg.get('text') or ''), idem)
            else:
                card = msg.get('card')
                if not isinstance(card, dict):
                    return {'ok': False, 'error': '卡片内容格式无效'}
                mid = self.api.send_card('open_id', open_id, card, idem)
        except FeishuError as exc:
            return {'ok': False, 'error': scrub(exc, 200)}

        now = self._clock()
        with self._lock:
            self._messages.pop(mid, None)
            self._messages[mid] = {'agent_id': agent_id_hex, 'open_id': open_id, 'at': now}
            while len(self._messages) > MAX_TRACKED_MESSAGES:
                self._messages.popitem(last=False)
        self._save_state()
        return {'ok': True, 'message_id': mid}

    def _do_update_card(self, agent_id_hex, msg):
        mid = str(msg.get('message_id') or '').strip()
        card = msg.get('card')
        if not mid or not isinstance(card, dict):
            return {'ok': False, 'error': '更新卡片参数无效'}
        with self._lock:
            owner = self._messages.get(mid)
        if owner is None or owner.get('agent_id') != agent_id_hex:
            return {'ok': False, 'error': '无权更新该飞书卡片'}
        try:
            self.api.update_card(mid, card)
            return {'ok': True}
        except FeishuError as exc:
            return {'ok': False, 'error': scrub(exc, 200)}
