"""Open platform API client: tenant token cache, send text / cards, update cards.

Sources (design doc, "调研结论"): 自建应用获取 tenant_access_token, 发送消息, 更新已发送的消息卡片,
频控策略, 通用错误码; the official Python SDK's token manager (refresh ten minutes early).
"""

import hashlib
import json
import logging
import random
import re
import threading
import time
import uuid as uuid_module
from urllib.parse import quote, urlencode

from .config import RECEIVE_ID_TYPES, Secret
from .errors import (FeishuApiError, FeishuAuthError, FeishuError, FeishuRateLimited, FeishuTransportError,
                     register_secret, scrub)
from .transport import UrllibTransport

log = logging.getLogger('tatai.integrations.feishu')

TOKEN_PATH_INTERNAL = '/open-apis/auth/v3/tenant_access_token/internal'
TOKEN_PATH_OAUTH = '/oauth/v3/token'
MESSAGES_PATH = '/open-apis/im/v1/messages'
CHATS_PATH = '/open-apis/im/v1/chats'

CARD_LIMIT = 30 * 1024      # interactive / post request body limit
TEXT_LIMIT = 150 * 1024     # text request body limit
UUID_LIMIT = 50             # im/v1/messages "uuid" dedupe key (1 hour window)

# The token is refreshed this long before the platform says it expires (official SDK: 10 min).
# The platform hands out a new token once less than 30 minutes remain, so 10 minutes is safe.
REFRESH_MARGIN = 600
MIN_TOKEN_LIFETIME = 60

TOKEN_INVALID_CODES = frozenset({99991661, 99991663, 99991665, 99991671})
RATE_LIMIT_CODES = frozenset({99991400, 230020})
RETRY_CODES = frozenset({230049, 20050, 1})  # "message is being sent", OAuth server error, busy
AUTH_CODES = frozenset({10003, 10014, 99991543, 99991662, 99991673, 20002, 20009, 20048, 20069, 20130})

_SAFE_KEY = re.compile(r'^[A-Za-z0-9_\-]{1,50}$')


class _Pacer:
    """Keeps calls for one key at least ``1 / qps`` seconds apart (the per-chat 5 QPS limits)."""

    def __init__(self, qps, clock, sleep, keep=512):
        self._gap = 1.0 / qps
        self._clock = clock
        self._sleep = sleep
        self._next = {}
        self._keep = keep
        self._lock = threading.Lock()

    def wait(self, key):
        with self._lock:
            now = self._clock()
            due = max(now, self._next.get(key, now))
            self._next[key] = due + self._gap
            if len(self._next) > self._keep:
                for stale in [k for k, t in self._next.items() if t < now][: len(self._next) - self._keep]:
                    del self._next[stale]
        if due > now:
            self._sleep(due - now)


def idempotency_uuid(key=None):
    """The ``uuid`` dedupe value for a send: the key itself when short and safe, else a hash."""
    if key is None:
        return uuid_module.uuid4().hex
    key = str(key)
    return key if _SAFE_KEY.match(key) else hashlib.sha256(key.encode('utf-8')).hexdigest()[:32]


class FeishuApiClient:
    """Thread-safe. All network goes through ``transport.request(method, url, headers, body, timeout)``.

    Retries (transport errors, HTTP 5xx, rate limits, "being sent") use exponential backoff with
    jitter, honouring ``x-ogw-ratelimit-reset``; a rejected token is dropped and fetched again once.
    Sends carry the platform's ``uuid`` dedupe key so a retry never posts the same message twice.
    """

    def __init__(self, config, transport=None, clock=time.monotonic, sleep=time.sleep, rng=random.random,
                 timeout=10.0, max_attempts=4, backoff=0.5, max_backoff=8.0, max_rate_wait=30.0):
        config.validate(need_recipient=False)
        self.config = config
        self._transport = transport or UrllibTransport()
        self._clock = clock
        self._sleep = sleep
        self._rng = rng
        self.timeout = timeout
        self.max_attempts = max(1, max_attempts)
        self.backoff = backoff
        self.max_backoff = max_backoff
        self.max_rate_wait = max_rate_wait
        self._token = Secret('')
        self._token_expires = 0.0
        self._token_lock = threading.Lock()
        self._chat_pacer = _Pacer(5, clock, sleep)
        self._update_pacer = _Pacer(5, clock, sleep)

    def __repr__(self):
        return 'FeishuApiClient(app_id=%r, domain=%r)' % (self.config.app_id, self.config.domain)

    # -- token ---------------------------------------------------------------------------------

    def tenant_token(self, force=False):
        """A valid ``tenant_access_token`` (as a plain string), fetched or from the cache."""
        with self._token_lock:
            if not force and self._token and self._clock() < self._token_expires:
                return self._token.reveal()
            token, lifetime = self._fetch_token()
            self._token = Secret(token)
            # Refresh early, but never treat a short-lived token as already expired.
            margin = min(REFRESH_MARGIN, max(lifetime - MIN_TOKEN_LIFETIME, 0) / 2)
            self._token_expires = self._clock() + lifetime - margin
            return token

    def invalidate_token(self):
        with self._token_lock:
            self._token = Secret('')
            self._token_expires = 0.0

    def token_expires_in(self):
        """Seconds until the cached token is refreshed (None when nothing is cached)."""
        return max(self._token_expires - self._clock(), 0) if self._token else None

    def _fetch_token(self):
        cfg = self.config
        if cfg.token_api == 'oauth':
            url = cfg.accounts_url + TOKEN_PATH_OAUTH
            body = urlencode({'grant_type': 'client_credentials', 'client_id': cfg.app_id,
                              'client_secret': cfg.app_secret.reveal()}).encode('ascii')
            headers = {'Content-Type': 'application/x-www-form-urlencoded'}
        else:
            url = cfg.open_url + TOKEN_PATH_INTERNAL
            body = json.dumps({'app_id': cfg.app_id, 'app_secret': cfg.app_secret.reveal()}).encode('utf-8')
            headers = {'Content-Type': 'application/json; charset=utf-8'}
        data = self._with_retries(lambda: self._exchange('POST', url, headers, body, token_call=True))
        if cfg.token_api == 'oauth':
            token, lifetime = data.get('access_token'), data.get('expires_in')
        else:
            token, lifetime = data.get('tenant_access_token'), data.get('expire')
        if not isinstance(token, str) or not token or not isinstance(lifetime, int) or lifetime <= 0:
            raise FeishuApiError('获取 tenant_access_token 的响应缺少凭证或有效期')
        register_secret(token)
        return token, lifetime

    # -- requests ------------------------------------------------------------------------------

    def call(self, method, path, query=None, body=None):
        """Authorized JSON call; returns the response ``data`` object (``{}`` when absent)."""
        url = self.config.open_url + path + ('?' + urlencode(query) if query else '')
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
        refreshed = []

        def attempt():
            headers = {'Authorization': 'Bearer ' + self.tenant_token(),
                       'Content-Type': 'application/json; charset=utf-8'}
            try:
                return self._exchange(method, url, headers, payload)
            except FeishuApiError as error:
                if error.code in TOKEN_INVALID_CODES and not refreshed:
                    refreshed.append(True)
                    self.invalidate_token()
                    error.retryable = True
                    error.immediate = True
                raise

        response = self._with_retries(attempt)
        data = response.get('data')
        return data if isinstance(data, dict) else {}

    def _exchange(self, method, url, headers, body, token_call=False):
        """One HTTP exchange -> the decoded JSON object, or a typed error."""
        response = self._transport.request(method, url, headers, body, self.timeout)
        try:
            data = json.loads(response.body.decode('utf-8')) if response.body else {}
        except (UnicodeDecodeError, ValueError):
            data = None
        if not isinstance(data, dict):
            if response.status >= 500 or response.status == 429:
                raise FeishuApiError('飞书接口暂时不可用', http_status=response.status, retryable=True)
            raise FeishuTransportError('飞书接口返回了无法解析的内容（HTTP %s）' % response.status)
        code = data.get('code', 0)
        code = code if isinstance(code, int) else -1
        if response.status < 400 and code == 0:
            return data
        message = data.get('msg') or data.get('error_description') or data.get('error') or 'request failed'
        log_id = ((data.get('error') or {}).get('log_id') if isinstance(data.get('error'), dict)
                  else None) or response.headers.get('x-tt-logid')
        args = ('飞书接口返回错误：%s' % scrub(message, 160), code, response.status, log_id)
        if response.status == 429 or code in RATE_LIMIT_CODES:
            raise FeishuRateLimited(*args, retry_after=_retry_after(response.headers))
        if token_call and (code in AUTH_CODES or response.status in (400, 401, 403)) and response.status < 500:
            raise FeishuAuthError('App ID 或 App Secret 无效，或应用未发布 / 未启用：%s' % scrub(message, 160),
                                  code, response.status, log_id)
        if code in TOKEN_INVALID_CODES:
            raise FeishuApiError(*args)
        raise FeishuApiError(*args, retryable=response.status >= 500 or code in RETRY_CODES)

    def _with_retries(self, attempt):
        failures = 0
        while True:
            try:
                return attempt()
            except FeishuError as error:
                failures += 1
                if not error.retryable or failures >= self.max_attempts:
                    raise
                if getattr(error, 'immediate', False):
                    continue
                delay = self._delay(failures, getattr(error, 'retry_after', None))
                if delay is None:
                    raise
                log.info('feishu request retry %d after %.1fs: %s', failures, delay, error)
                self._sleep(delay)

    def _delay(self, failures, retry_after):
        if retry_after is not None:
            # The platform's suggestion wins; a wait longer than we are willing to block is the
            # caller's problem (FeishuRateLimited.retry_after tells them how long).
            return None if retry_after > self.max_rate_wait else max(retry_after, 0.0)
        base = min(self.max_backoff, self.backoff * (2 ** (failures - 1)))
        return base * (0.5 + self._rng() / 2)

    # -- messages ------------------------------------------------------------------------------

    def send_text(self, receive_id_type, receive_id, text, idempotency_key=None):
        return self.send_text_ex(receive_id_type, receive_id, text, idempotency_key)[0]

    def send_text_ex(self, receive_id_type, receive_id, text, idempotency_key=None):
        content = json.dumps({'text': str(text)}, ensure_ascii=False)
        return self._send_ex(receive_id_type, receive_id, 'text', content, TEXT_LIMIT, idempotency_key)

    def send_card(self, receive_id_type, receive_id, card, idempotency_key=None):
        return self.send_card_ex(receive_id_type, receive_id, card, idempotency_key)[0]

    def send_card_ex(self, receive_id_type, receive_id, card, idempotency_key=None):
        content = json.dumps(card, ensure_ascii=False, separators=(',', ':'))
        return self._send_ex(receive_id_type, receive_id, 'interactive', content, CARD_LIMIT, idempotency_key)

    def update_card(self, message_id, card):
        if not isinstance(message_id, str) or not re.match(r'^[A-Za-z0-9_\-]{1,128}$', message_id):
            raise FeishuApiError('message_id 格式不对')
        content = json.dumps(card, ensure_ascii=False, separators=(',', ':'))
        _check_size(content, CARD_LIMIT)
        self._update_pacer.wait(message_id)
        self.call('PATCH', MESSAGES_PATH + '/' + quote(message_id, safe=''), body={'content': content})

    def get_message_chat_id(self, message_id):
        if not isinstance(message_id, str) or not re.match(r'^[A-Za-z0-9_\-]{1,128}$', message_id):
            raise FeishuApiError('message_id 格式不对')
        data = self.call('GET', MESSAGES_PATH + '/' + quote(message_id, safe=''))
        items = data.get('items') if isinstance(data.get('items'), list) else []
        if items and isinstance(items[0], dict):
            chat_id = items[0].get('chat_id')
            if isinstance(chat_id, str):
                return chat_id.strip()
        return ''

    # -- chat tabs (pinned fixed entries on p2p / group chats) --------------------------------

    def _validate_chat_id(self, chat_id):
        if not isinstance(chat_id, str) or not re.match(r'^[A-Za-z0-9_\-]{1,128}$', chat_id):
            raise FeishuApiError('chat_id 格式不对')
        return quote(chat_id, safe='')

    def list_chat_tabs(self, chat_id):
        cid = self._validate_chat_id(chat_id)
        data = self.call('GET', f'{CHATS_PATH}/{cid}/chat_tabs/list_tabs')
        tabs = data.get('chat_tabs')
        return list(tabs) if isinstance(tabs, list) else []

    def create_chat_tabs(self, chat_id, chat_tabs):
        cid = self._validate_chat_id(chat_id)
        data = self.call('POST', f'{CHATS_PATH}/{cid}/chat_tabs', body={'chat_tabs': list(chat_tabs)})
        tabs = data.get('chat_tabs')
        return list(tabs) if isinstance(tabs, list) else []

    def update_chat_tabs(self, chat_id, chat_tabs):
        cid = self._validate_chat_id(chat_id)
        data = self.call('POST', f'{CHATS_PATH}/{cid}/chat_tabs/update_tabs', body={'chat_tabs': list(chat_tabs)})
        tabs = data.get('chat_tabs')
        return list(tabs) if isinstance(tabs, list) else []

    def delete_chat_tabs(self, chat_id, tab_ids):
        cid = self._validate_chat_id(chat_id)
        data = self.call('DELETE', f'{CHATS_PATH}/{cid}/chat_tabs/delete_tabs', body={'tab_ids': list(tab_ids)})
        tabs = data.get('chat_tabs')
        return list(tabs) if isinstance(tabs, list) else []

    def _send(self, receive_id_type, receive_id, msg_type, content, limit, idempotency_key):
        return self._send_ex(receive_id_type, receive_id, msg_type, content, limit, idempotency_key)[0]

    def _send_ex(self, receive_id_type, receive_id, msg_type, content, limit, idempotency_key):
        if receive_id_type not in RECEIVE_ID_TYPES:
            raise FeishuApiError('receive_id_type 不支持：%s' % receive_id_type)
        _check_size(content, limit)
        self._chat_pacer.wait((receive_id_type, receive_id))
        body = {'receive_id': receive_id, 'msg_type': msg_type, 'content': content,
                'uuid': idempotency_uuid(idempotency_key)}
        data = self.call('POST', MESSAGES_PATH, query={'receive_id_type': receive_id_type}, body=body)
        message_id = data.get('message_id')
        if not isinstance(message_id, str) or not message_id:
            raise FeishuApiError('发送成功但响应里没有 message_id')
        chat_id = data.get('chat_id') if isinstance(data.get('chat_id'), str) else ''
        return message_id, chat_id.strip()


def _check_size(content, limit):
    size = len(content.encode('utf-8'))
    if size > limit:
        raise FeishuApiError('消息内容 %d 字节，超过飞书上限 %d 字节' % (size, limit))


def _retry_after(headers):
    for name in ('x-ogw-ratelimit-reset', 'retry-after'):
        value = headers.get(name)
        if value is not None:
            try:
                return max(float(value), 0.0)
            except ValueError:
                pass
    return None
