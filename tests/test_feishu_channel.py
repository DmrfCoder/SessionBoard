"""Feishu direct channel (tatai/integrations/feishu): API client, long connection, frames, cards.

Everything runs against loopback servers or injected fakes; no request leaves the machine. The
tests that drive a real WebSocket need the optional `websockets` package and are skipped without
it (system python3); `make test` runs them on the repository virtualenv.
"""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import queue
import socket
import sys
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tatai.integrations import Action, ActionReply, Delivery, Notice, NotificationChannel  # noqa: E402
from tatai.integrations.feishu import (FeishuApiClient, FeishuApiError, FeishuAuthError, FeishuChannel,  # noqa: E402
                                       FeishuConfig, FeishuConfigError, FeishuConnectionError, FeishuRateLimited,
                                       FeishuTransportError, FeishuUnavailable, FrameError, LongConnectionClient,
                                       Recipient, Secret, action_from_event, websockets_available)
from tatai.integrations.feishu import cards, longconn as lc  # noqa: E402
from tatai.integrations.feishu.frame import Frame, decode_frame, encode_frame, ping_frame  # noqa: E402

HAVE_WEBSOCKETS = websockets_available()
requires_websockets = unittest.skipUnless(HAVE_WEBSOCKETS, 'websockets 未安装：跳过真实 WebSocket 测试（用 .venv 运行）')

APP_ID = 'cli_test0001'
APP_SECRET = 'SECRET-abcdefghijklmnop'
TOKEN = 't-' + 'k' * 32


# -- loopback open platform --------------------------------------------------------------------

class FakePlatform:
    """A loopback HTTP server with scripted answers per (method, path). The last answer repeats."""

    def __init__(self):
        self.requests = []
        self.routes = {}
        self.lock = threading.Lock()
        platform = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                parts = urlsplit(self.path)
                record = {'method': self.command, 'path': parts.path, 'query': parse_qs(parts.query),
                          'headers': {k.lower(): v for k, v in self.headers.items()}, 'raw': raw}
                try:
                    record['json'] = json.loads(raw.decode('utf-8')) if raw else None
                except ValueError:
                    record['json'] = None
                with platform.lock:
                    platform.requests.append(record)
                    answers = platform.routes.get((self.command, parts.path)) or [(404, {'code': 404, 'msg': 'no route'})]
                    answer = answers.pop(0) if len(answers) > 1 else answers[0]
                if callable(answer):
                    answer = answer(record)
                status, body = answer[0], answer[1]
                headers = answer[2] if len(answer) > 2 else {}
                data = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_DELETE = _handle

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def route(self, method, path, *answers):
        with self.lock:
            self.routes[(method, path)] = list(answers)

    def calls(self, method, path):
        with self.lock:
            return [r for r in self.requests if r['method'] == method and r['path'] == path]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


TOKEN_PATH = '/open-apis/auth/v3/tenant_access_token/internal'
MSG_PATH = '/open-apis/im/v1/messages'


def token_ok(token=TOKEN, expire=7200):
    return (200, {'code': 0, 'msg': 'ok', 'tenant_access_token': token, 'expire': expire})


def sent_ok(message_id='om_1'):
    return (200, {'code': 0, 'msg': 'success', 'data': {'message_id': message_id}})


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def free_port():
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_until(predicate, timeout=5.0, step=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    raise AssertionError('condition not met within %.1fs' % timeout)


class PlatformCase(unittest.TestCase):
    def setUp(self):
        self.platform = FakePlatform()
        self.addCleanup(self.platform.close)
        self.config = FeishuConfig(APP_ID, Secret(APP_SECRET), Recipient('open_id', 'ou_owner01'),
                                   open_base=self.platform.base, accounts_base=self.platform.base)
        self.clock = FakeClock()

    def client(self, **kw):
        kw.setdefault('clock', self.clock)
        kw.setdefault('sleep', self.clock.sleep)
        kw.setdefault('rng', lambda: 0.5)
        kw.setdefault('timeout', 3)
        return FeishuApiClient(kw.pop('config', self.config), **kw)


# -- config ------------------------------------------------------------------------------------

class ConfigTests(unittest.TestCase):
    def test_valid_config_and_brand_hosts(self):
        cfg = FeishuConfig(APP_ID, APP_SECRET, Recipient('chat_id', 'oc_group1')).validate()
        self.assertEqual(cfg.open_url, 'https://open.feishu.cn')
        self.assertEqual(cfg.accounts_url, 'https://accounts.feishu.cn')
        lark = FeishuConfig(APP_ID, APP_SECRET, Recipient('email', 'me@example.com'), domain='lark').validate()
        self.assertEqual(lark.open_url, 'https://open.larksuite.com')
        self.assertEqual(lark.accounts_url, 'https://accounts.larksuite.com')

    def test_invalid_fields_name_the_field(self):
        cases = [
            (dict(app_id=''), 'app_id'),
            (dict(app_id='has space'), 'app_id'),
            (dict(app_secret=''), 'app_secret'),
            (dict(domain='example'), 'domain'),
            (dict(token_api='magic'), 'token_api'),
            (dict(recipient=Recipient('phone', '123')), 'recipient.id_type'),
            (dict(recipient=Recipient('open_id', 'on_wrongprefix')), 'recipient.id'),
            (dict(recipient=Recipient('email', 'not-an-email')), 'recipient.id'),
            (dict(recipient=None), 'recipient'),
            (dict(open_base='http://open.feishu.cn'), 'open_base'),
            (dict(open_base='https://open.feishu.cn/path'), 'open_base'),
        ]
        for change, field in cases:
            args = dict(app_id=APP_ID, app_secret=APP_SECRET, recipient=Recipient('open_id', 'ou_x1'))
            args.update(change)
            with self.subTest(change=change):
                with self.assertRaises(FeishuConfigError) as ctx:
                    FeishuConfig(**args).validate()
                self.assertEqual(ctx.exception.field, field)
                self.assertNotIn(APP_SECRET, str(ctx.exception))

    def test_loopback_http_override_is_allowed(self):
        FeishuConfig(APP_ID, APP_SECRET, open_base='http://127.0.0.1:9').validate(need_recipient=False)
        FeishuConfig(APP_ID, APP_SECRET, open_base='http://localhost:9').validate(need_recipient=False)

    def test_secret_never_printed(self):
        cfg = FeishuConfig.from_mapping({'app_id': APP_ID, 'app_secret': APP_SECRET,
                                         'recipient': {'id_type': 'open_id', 'id': 'ou_x1'}})
        for text in (repr(cfg), str(cfg), '%s' % (cfg,), repr(cfg.app_secret), str(cfg.app_secret),
                     json.dumps(cfg.public_dict())):
            self.assertNotIn(APP_SECRET, text)
        self.assertEqual(cfg.app_secret.reveal(), APP_SECRET)
        self.assertTrue(cfg.public_dict()['app_secret_set'])
        self.assertNotIn('app_secret', cfg.public_dict())
        with self.assertRaises(TypeError):
            import pickle
            pickle.dumps(cfg.app_secret)


# -- API client --------------------------------------------------------------------------------

class TokenTests(PlatformCase):
    def test_token_fetched_once_and_cached(self):
        self.platform.route('POST', TOKEN_PATH, token_ok())
        self.platform.route('POST', MSG_PATH, sent_ok('om_a'), sent_ok('om_b'))
        api = self.client()
        self.assertEqual(api.send_text('open_id', 'ou_owner01', 'hi'), 'om_a')
        self.assertEqual(api.send_text('open_id', 'ou_owner01', 'again'), 'om_b')
        tokens = self.platform.calls('POST', TOKEN_PATH)
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]['json'], {'app_id': APP_ID, 'app_secret': APP_SECRET})
        self.assertTrue(tokens[0]['headers']['content-type'].startswith('application/json'))
        for call in self.platform.calls('POST', MSG_PATH):
            self.assertEqual(call['headers']['authorization'], 'Bearer ' + TOKEN)

    def test_token_refreshed_ten_minutes_before_expiry(self):
        self.platform.route('POST', TOKEN_PATH, token_ok('t-first' + 'x' * 20), token_ok('t-second' + 'x' * 20))
        api = self.client()
        self.assertTrue(api.tenant_token().startswith('t-first'))
        self.clock.now += 7200 - 600 - 1
        self.assertTrue(api.tenant_token().startswith('t-first'))
        self.clock.now += 2
        self.assertTrue(api.tenant_token().startswith('t-second'))
        self.assertEqual(len(self.platform.calls('POST', TOKEN_PATH)), 2)

    def test_short_lived_token_is_still_used(self):
        self.platform.route('POST', TOKEN_PATH, token_ok(expire=100))
        api = self.client()
        api.tenant_token()
        self.assertAlmostEqual(api.token_expires_in(), 80)
        self.clock.now += 79
        api.tenant_token()
        self.assertEqual(len(self.platform.calls('POST', TOKEN_PATH)), 1)

    def test_oauth_token_api(self):
        cfg = FeishuConfig(APP_ID, APP_SECRET, open_base=self.platform.base, accounts_base=self.platform.base,
                           token_api='oauth')
        self.platform.route('POST', '/oauth/v3/token',
                            (200, {'code': 0, 'access_token': 'eyJ' + 'a' * 40, 'expires_in': 7200, 'token_type': 'Bearer'}))
        api = self.client(config=cfg)
        self.assertTrue(api.tenant_token().startswith('eyJ'))
        call = self.platform.calls('POST', '/oauth/v3/token')[0]
        self.assertEqual(call['headers']['content-type'], 'application/x-www-form-urlencoded')
        self.assertEqual(parse_qs(call['raw'].decode()), {'grant_type': ['client_credentials'],
                                                          'client_id': [APP_ID], 'client_secret': [APP_SECRET]})

    def test_bad_credentials_raise_auth_error_without_secret(self):
        self.platform.route('POST', TOKEN_PATH, (400, {'code': 10014, 'msg': 'app secret invalid: ' + APP_SECRET}))
        api = self.client()
        with self.assertRaises(FeishuAuthError) as ctx:
            api.tenant_token()
        self.assertEqual(ctx.exception.code, 10014)
        self.assertNotIn(APP_SECRET, str(ctx.exception))
        self.assertNotIn(APP_SECRET, repr(ctx.exception))
        self.assertEqual(len(self.platform.calls('POST', TOKEN_PATH)), 1)

    def test_token_response_without_token_is_an_error(self):
        self.platform.route('POST', TOKEN_PATH, (200, {'code': 0, 'msg': 'ok'}))
        with self.assertRaises(FeishuApiError):
            self.client().tenant_token()

    def test_rejected_token_is_fetched_again_once(self):
        self.platform.route('POST', TOKEN_PATH, token_ok('t-old' + 'y' * 20), token_ok('t-new' + 'y' * 20))
        self.platform.route('POST', MSG_PATH, (400, {'code': 99991663, 'msg': 'Invalid access token'}), sent_ok())
        api = self.client()
        self.assertEqual(api.send_text('open_id', 'ou_owner01', 'hi'), 'om_1')
        auths = [c['headers']['authorization'] for c in self.platform.calls('POST', MSG_PATH)]
        self.assertEqual([a.split()[1][:5] for a in auths], ['t-old', 't-new'])
        self.assertEqual(self.clock.sleeps, [])

    def test_token_rejected_twice_gives_up(self):
        self.platform.route('POST', TOKEN_PATH, token_ok())
        self.platform.route('POST', MSG_PATH, (400, {'code': 99991663, 'msg': 'Invalid access token'}))
        with self.assertRaises(FeishuApiError) as ctx:
            self.client().send_text('open_id', 'ou_owner01', 'hi')
        self.assertEqual(ctx.exception.code, 99991663)
        self.assertEqual(len(self.platform.calls('POST', MSG_PATH)), 2)


class MessageTests(PlatformCase):
    def setUp(self):
        super().setUp()
        self.platform.route('POST', TOKEN_PATH, token_ok())

    def test_send_card_request_format(self):
        self.platform.route('POST', MSG_PATH, sent_ok('om_card'))
        card = cards.text_card('你好')
        message_id = self.client().send_card('chat_id', 'oc_group1', card, idempotency_key='turn-42')
        self.assertEqual(message_id, 'om_card')
        call = self.platform.calls('POST', MSG_PATH)[0]
        self.assertEqual(call['query'], {'receive_id_type': ['chat_id']})
        self.assertEqual(call['headers']['content-type'], 'application/json; charset=utf-8')
        body = call['json']
        self.assertEqual(set(body), {'receive_id', 'msg_type', 'content', 'uuid'})
        self.assertEqual(body['receive_id'], 'oc_group1')
        self.assertEqual(body['msg_type'], 'interactive')
        self.assertEqual(json.loads(body['content']), card)
        self.assertEqual(body['uuid'], 'turn-42')

    def test_send_text_and_long_keys_are_hashed(self):
        self.platform.route('POST', MSG_PATH, sent_ok())
        self.client().send_text('email', 'me@example.com', '完成了', idempotency_key='x' * 80)
        body = self.platform.calls('POST', MSG_PATH)[0]['json']
        self.assertEqual(json.loads(body['content']), {'text': '完成了'})
        self.assertEqual(body['msg_type'], 'text')
        self.assertLessEqual(len(body['uuid']), 50)
        self.assertEqual(self.platform.calls('POST', MSG_PATH)[0]['query'], {'receive_id_type': ['email']})

    def test_update_card_request_format(self):
        self.platform.route('PATCH', MSG_PATH + '/om_9', (200, {'code': 0, 'msg': 'success', 'data': {}}))
        card = cards.text_card('已处理')
        self.client().update_card('om_9', card)
        call = self.platform.calls('PATCH', MSG_PATH + '/om_9')[0]
        self.assertEqual(set(call['json']), {'content'})
        self.assertEqual(json.loads(call['json']['content']), card)
        self.assertEqual(call['headers']['authorization'], 'Bearer ' + TOKEN)

    def test_update_rejects_odd_message_ids(self):
        with self.assertRaises(FeishuApiError):
            self.client().update_card('../../auth', cards.text_card('x'))
        self.assertEqual(self.platform.calls('PATCH', MSG_PATH + '/../../auth'), [])

    def test_server_errors_retry_with_the_same_dedupe_key(self):
        self.platform.route('POST', MSG_PATH, (500, b'oops'), (503, {'code': 1, 'msg': 'busy'}), sent_ok())
        self.assertEqual(self.client().send_text('open_id', 'ou_owner01', 'hi'), 'om_1')
        calls = self.platform.calls('POST', MSG_PATH)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len({c['json']['uuid'] for c in calls}), 1)
        self.assertEqual(self.clock.sleeps, [0.5 * 0.75, 1.0 * 0.75])  # exponential backoff with jitter

    def test_rate_limit_waits_for_the_suggested_time(self):
        self.platform.route('POST', MSG_PATH,
                            (429, {'code': 99991400, 'msg': 'request trigger frequency limit'},
                             {'x-ogw-ratelimit-reset': '2'}),
                            sent_ok())
        self.client().send_text('open_id', 'ou_owner01', 'hi')
        self.assertEqual(self.clock.sleeps, [2.0])

    def test_rate_limit_longer_than_we_wait_raises(self):
        self.platform.route('POST', MSG_PATH,
                            (429, {'code': 99991400, 'msg': 'limit'}, {'x-ogw-ratelimit-reset': '120'}))
        with self.assertRaises(FeishuRateLimited) as ctx:
            self.client().send_text('open_id', 'ou_owner01', 'hi')
        self.assertEqual(ctx.exception.retry_after, 120)
        self.assertEqual(len(self.platform.calls('POST', MSG_PATH)), 1)

    def test_message_frequency_code_is_retried(self):
        self.platform.route('POST', MSG_PATH, (400, {'code': 230020, 'msg': 'frequency limit'}), sent_ok())
        self.client().send_text('open_id', 'ou_owner01', 'hi')
        self.assertEqual(len(self.clock.sleeps), 1)

    def test_retries_are_bounded(self):
        self.platform.route('POST', MSG_PATH, (502, b'bad gateway'))
        with self.assertRaises(FeishuApiError) as ctx:
            self.client(max_attempts=3).send_text('open_id', 'ou_owner01', 'hi')
        self.assertEqual(ctx.exception.http_status, 502)
        self.assertEqual(len(self.platform.calls('POST', MSG_PATH)), 3)

    def test_client_errors_are_not_retried(self):
        self.platform.route('POST', MSG_PATH, (400, {'code': 230002, 'msg': 'The bot can not be outside the group.',
                                                     'error': {'log_id': 'LOG123'}}))
        with self.assertRaises(FeishuApiError) as ctx:
            self.client().send_text('chat_id', 'oc_group1', 'hi')
        self.assertEqual(ctx.exception.code, 230002)
        self.assertEqual(ctx.exception.log_id, 'LOG123')
        self.assertIn('LOG123', str(ctx.exception))
        self.assertEqual(len(self.platform.calls('POST', MSG_PATH)), 1)
        self.assertEqual(self.clock.sleeps, [])

    def test_unreadable_success_body(self):
        self.platform.route('POST', MSG_PATH, (200, b'<html>proxy</html>'))
        with self.assertRaises(FeishuTransportError):
            self.client(max_attempts=1).send_text('open_id', 'ou_owner01', 'hi')
        self.platform.route('POST', MSG_PATH, (200, {'code': 0, 'data': {}}))
        with self.assertRaises(FeishuApiError):
            self.client().send_text('open_id', 'ou_owner01', 'hi')

    def test_network_failure_retries_then_raises(self):
        cfg = FeishuConfig(APP_ID, APP_SECRET, open_base='http://127.0.0.1:%d' % free_port())
        with self.assertRaises(FeishuTransportError) as ctx:
            self.client(config=cfg, max_attempts=2).tenant_token()
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertNotIn(APP_SECRET, str(ctx.exception))

    def test_oversized_card_is_refused_locally(self):
        big = cards.text_card('x')
        big['body']['elements'] = [{'tag': 'div', 'text': {'tag': 'plain_text', 'content': 'y' * 1000}}] * 40
        with self.assertRaises(FeishuApiError):
            self.client().send_card('open_id', 'ou_owner01', big)
        self.assertEqual(self.platform.calls('POST', MSG_PATH), [])

    def test_unknown_receive_id_type(self):
        with self.assertRaises(FeishuApiError):
            self.client().send_text('phone', '123', 'hi')

    def test_errors_never_echo_credentials(self):
        self.platform.route('POST', MSG_PATH, (400, {'code': 230001, 'msg': 'bad %s and Bearer %s' % (APP_SECRET, TOKEN)}))
        api = self.client()
        with self.assertRaises(FeishuApiError) as ctx:
            api.send_text('open_id', 'ou_owner01', 'hi')
        for text in (str(ctx.exception), repr(ctx.exception), repr(api)):
            self.assertNotIn(APP_SECRET, text)
            self.assertNotIn(TOKEN, text)

    def test_same_chat_is_paced_to_five_per_second(self):
        self.platform.route('POST', MSG_PATH, sent_ok())
        api = self.client()
        api.send_text('open_id', 'ou_owner01', 'a')
        api.send_text('open_id', 'ou_owner01', 'b')
        api.send_text('chat_id', 'oc_other1', 'c')
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertAlmostEqual(self.clock.sleeps[0], 0.2)


# -- frames ------------------------------------------------------------------------------------

class FrameTests(unittest.TestCase):
    def test_known_encoding(self):
        frame = Frame(seq_id=1, log_id=2, service=3, method=1, headers=[('type', 'event')], payload=b'{}')
        expected = bytes.fromhex('08011002180320012a0d0a0474797065120565766' '56e74' '42027b7d')
        self.assertEqual(encode_frame(frame), expected)
        self.assertEqual(decode_frame(expected), frame)

    def test_round_trip_all_fields(self):
        frame = Frame(seq_id=(1 << 64) - 1, log_id=300, service=-5, method=0,
                      headers=[('type', 'pong'), ('message_id', '消息'), ('empty', '')],
                      payload_encoding='json', payload_type='x', payload=b'\x00\xff' * 300, log_id_new='abc')
        self.assertEqual(decode_frame(encode_frame(frame)), frame)
        self.assertEqual(decode_frame(Frame().encode()), Frame())

    def test_ping_frame(self):
        frame = decode_frame(ping_frame(7).encode())
        self.assertEqual((frame.method, frame.service, frame.header('type'), frame.payload), (0, 7, 'ping', None))

    def test_unknown_fields_are_skipped(self):
        base = encode_frame(Frame(seq_id=1, method=1))
        extra = (bytes([0x50]) + b'\x96\x01'                          # field 10 varint
                 + bytes([0x59]) + b'\x01' * 8                         # field 11 fixed64
                 + bytes([0x65]) + b'\x02' * 4                         # field 12 fixed32
                 + bytes([0x6a, 0x03]) + b'abc')                       # field 13 bytes
        self.assertEqual(decode_frame(base + extra), Frame(seq_id=1, method=1))

    def test_malformed_input_is_rejected(self):
        good = encode_frame(Frame(seq_id=1, log_id=2, service=3, method=1, headers=[('a', 'b')], payload=b'xy'))
        cases = {
            'truncated': good[:-1],
            'truncated varint': b'\x08\xff',
            'overlong varint': b'\x08' + b'\xff' * 10 + b'\x01',
            'length overrun': good[:8] + b'\x42\x7f' + b'x',
            'group wire type': good + b'\x0b',
            'field zero': b'\x00\x00' + good,
            'missing required': b'\x08\x01\x10\x02',
            'payload as varint': good + b'\x40\x01',
            'header without value': good[:8] + b'\x2a\x03\x0a\x01a',
            'header not utf8': good[:8] + b'\x2a\x06\x0a\x01\xff\x12\x01b',
            'not bytes': 'text',
        }
        for name, data in cases.items():
            with self.subTest(name):
                with self.assertRaises(FrameError):
                    decode_frame(data)

    def test_encode_validates(self):
        for frame in (Frame(seq_id=-1), Frame(service=1 << 31), Frame(headers=[('k', None)])):
            with self.assertRaises(FrameError):
                encode_frame(frame)


# -- cards -------------------------------------------------------------------------------------

ALLOWED_TAGS = {'div', 'plain_text', 'markdown', 'hr', 'column_set', 'column', 'button'}


def walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def callback_values(card):
    return [b['value'] for n in walk(card) if n.get('tag') == 'button'
            for b in n['behaviors'] if b['type'] == 'callback']


def button_texts(card):
    return [n['text']['content'] for n in walk(card) if n.get('tag') == 'button']


TICKET = {
    'id': 'tk_01', 'session_id': 's1', 'turn_id': 't1', 'endpoint': 'claude_cli', 'channel': 'claude_stdio',
    'host_ref': {'request_id': 'secret-host-ref'}, 'kind': 'command', 'tool': 'Bash',
    'title': 'npm test', 'summary': 'Run the tests <at id=all></at>',
    'detail': {'command': 'npm test -- --watch=false', 'cwd': '/tmp/proj', 'raw': {'command': 'npm test'}},
    'risk': {'reason': '会访问网络'}, 'options': ['allow_once', 'allow_session', 'deny', 'deny_and_stop'],
    'remember': {'rule': 'Bash(npm test:*)'}, 'created_at': 1, 'expires_at': 4102444800, 'state': 'pending',
}


class CardTests(unittest.TestCase):
    def assert_wellformed(self, card):
        self.assertEqual(card['schema'], '2.0')
        self.assertTrue(card['config']['update_multi'])
        self.assertIn('title', card['header'])
        for node in walk(card['body']):
            if 'tag' in node:
                self.assertIn(node['tag'], ALLOWED_TAGS)
        self.assertLess(len(json.dumps(card, ensure_ascii=False).encode()), 30 * 1024)

    def assert_user_text_is_plain(self, card, text):
        for node in walk(card):
            if node.get('tag') == 'markdown':
                self.assertNotIn(text, node['content'])

    def test_completion_card(self):
        card = cards.completion_card({'title': '修复登录', 'host': 'Claude', 'project': 'demo',
                                      'summary': '改好了 <at id=all></at>', 'url': 'https://example.com/b?task=s1'})
        self.assert_wellformed(card)
        self.assertEqual(card['header']['template'], 'green')
        self.assertEqual(callback_values(card), [])
        urls = [b['default_url'] for n in walk(card) if n.get('tag') == 'button' for b in n['behaviors']]
        self.assertEqual(urls, ['https://example.com/b?task=s1'])
        text = json.dumps(card, ensure_ascii=False)
        for part in ('修复登录', 'Claude', 'demo', '改好了'):
            self.assertIn(part, text)
        self.assert_user_text_is_plain(card, '<at id=all>')
        self.assertEqual(cards.completion_card({'title': 'x', 'failed': True})['header']['template'], 'red')

    def test_completion_card_folded_form(self):
        card = cards.completion_card({'title': '修复登录', 'url': 'https://example.com/'}, superseded=True)
        self.assert_wellformed(card)
        self.assertEqual(card['header']['template'], 'grey')
        self.assertIn('新结果', json.dumps(card, ensure_ascii=False))

    def test_unsafe_links_are_dropped(self):
        card = cards.completion_card({'title': 'x', 'url': 'javascript:alert(1)'})
        self.assertEqual(button_texts(card), [])

    def test_question_card_buttons_carry_only_ids(self):
        options = [{'id': str(i), 'label': '选项 %d 含密码 hunter2' % i} for i in range(8)]
        card = cards.question_card({'request_id': 'req_7', 'question': '用哪个方案？', 'options': options,
                                    'title': '重构', 'endpoint': 'codex_app', 'url': 'https://example.com/'})
        self.assert_wellformed(card)
        values = callback_values(card)
        self.assertEqual(len(values), cards.MAX_OPTIONS)
        self.assertEqual(values[0], {'tt': 1, 'k': 'q', 'id': 'req_7', 'c': '0'})
        self.assertNotIn('hunter2', json.dumps(values))
        self.assertIn('打开会话', button_texts(card))
        self.assertIn('Codex', json.dumps(card, ensure_ascii=False))

    def test_question_card_includes_full_context_and_untruncated_long_options(self):
        long_opt_1 = '(Recommended) 同意这套完整方案（四级软惩罚求解器 + 表头修正 + 线上异步全局巡检 + 严重异常飞书提醒），先本地实现并跑历史真实数据回放给我看结果再上线'
        long_opt_2 = '同意这套完整方案，巡检结果先只落后台库不发飞书提醒，先本地实现并跑回放结果给我看'
        ctx = '### 整体组合方案说明\n\n- **四级热态软惩罚求解器**：零新增失败\n- **线上异步全局巡检**：发现异常自动告警 <at id=all></at>'
        card = cards.question_card({
            'request_id': 'req_long_q',
            'device': '工作mac',
            'project': 'jofun-eat',
            'title': 'eat问题优化',
            'model': 'gemini-4-carbon-high',
            'context': ctx,
            'question': '确认采用「线上异步全局巡检」后，本次落地的范围与推进节奏选哪个？',
            'options': [
                {'id': '0', 'label': long_opt_1},
                {'id': '1', 'label': long_opt_2},
            ],
            'url': 'https://jofun.net/tower/work/?task=s1',
        })
        self.assert_wellformed(card)
        self.assert_user_text_is_plain(card, '<at id=all>')
        body_json = json.dumps(card['body'], ensure_ascii=False)
        self.assertIn('整体组合方案说明', body_json)
        self.assertIn('四级热态软惩罚求解器', body_json)
        self.assertIn('严重异常飞书提醒），先本地实现并跑历史真实数据回放给我看结果再上线', body_json)
        self.assertIn('巡检结果先只落后台库不发飞书提醒，先本地实现并跑回放结果给我看', body_json)
        btn_labels = button_texts(card)
        self.assertEqual(btn_labels, ['选择 1（推荐）', '选择 2', '打开会话'])
        self.assertEqual([v['c'] for v in callback_values(card)], ['0', '1'])

    def test_question_card_handled_form(self):
        card = cards.question_card({'request_id': 'req_7', 'question': 'Q', 'title': 't', 'state': 'answered',
                                    'answer': '方案 A', 'answered_via': 'feishu',
                                    'options': [{'id': '0', 'label': '方案 A'}]})
        self.assert_wellformed(card)
        self.assertEqual(callback_values(card), [])
        self.assertIn('已回答：「方案 A」（来自飞书）', json.dumps(card, ensure_ascii=False))
        self.assertEqual(card['header']['template'], 'grey')

    def test_approval_card_renders_ticket(self):
        card = cards.approval_card(TICKET, url='https://example.com/')
        self.assert_wellformed(card)
        text = json.dumps(card, ensure_ascii=False)
        for part in ('npm test', 'Run the tests', 'npm test -- --watch=false', '/tmp/proj', '会访问网络', 'Claude', '执行命令'):
            self.assertIn(part, text)
        for secret in ('secret-host-ref', 'Bash(npm test:*)'):
            self.assertNotIn(secret, text)
        self.assert_user_text_is_plain(card, '<at id=all>')
        self.assertEqual(button_texts(card), ['批准', '本会话都允许', '拒绝', '拒绝并停止本轮', '打开会话'])
        values = callback_values(card)
        self.assertEqual([v['c'] for v in values], ['allow_once', 'allow_session', 'deny', 'deny_and_stop'])
        for value in values:
            self.assertEqual(set(value), {'tt', 'k', 'id', 'c'})
            self.assertEqual((value['k'], value['id']), ('a', 'tk_01'))

    def test_approval_card_shows_only_offered_decisions(self):
        ticket = dict(TICKET, options=['allow_once', 'deny', 'deny_with_message'])
        card = cards.approval_card(ticket)
        self.assertEqual([v['c'] for v in callback_values(card)], ['allow_once', 'deny'])
        self.assertIn('请到看板处理', json.dumps(card, ensure_ascii=False))
        self.assertEqual(callback_values(cards.approval_card(dict(TICKET, options=[]))), [])

    def test_approval_card_file_changes(self):
        files = [{'path': 'src/f%d.py' % i, 'change': 'update', 'diff': 'SECRET DIFF'} for i in range(12)]
        card = cards.approval_card(dict(TICKET, kind='file_change', detail={'files': files}))
        text = json.dumps(card, ensure_ascii=False)
        self.assertIn('文件改动（12 个）', text)
        self.assertIn('修改  src/f0.py', text)
        self.assertNotIn('src/f9.py', text)
        self.assertIn('另有 4 个文件', text)
        self.assertNotIn('SECRET DIFF', text)

    def test_approval_card_handled_forms(self):
        approved = cards.approval_card(dict(TICKET, state='approved', decision='allow_session',
                                            decided_by={'via': 'feishu', 'at': 0}))
        self.assert_wellformed(approved)
        self.assertEqual(callback_values(approved), [])
        self.assertEqual(approved['header']['template'], 'green')
        self.assertIn('已批准（本会话内不再询问）（来自飞书）', json.dumps(approved, ensure_ascii=False))
        for state, words in (('denied', '已拒绝'), ('expired', '已过期'), ('superseded', '撤回'), ('cancelled', '已取消')):
            card = cards.approval_card(dict(TICKET, state=state))
            self.assertEqual(callback_values(card), [])
            self.assertIn(words, json.dumps(card, ensure_ascii=False))

    def test_long_inputs_stay_small(self):
        huge = 'x' * 100000
        ticket = dict(TICKET, title=huge, summary=huge, detail={'command': huge, 'cwd': huge,
                                                                'files': [{'path': huge}] * 50})
        for card in (cards.approval_card(ticket), cards.completion_card({'title': huge, 'summary': huge}),
                     cards.question_card({'request_id': 'r', 'question': huge, 'title': huge,
                                          'options': [{'id': str(i), 'label': huge} for i in range(6)]})):
            self.assert_wellformed(card)

    def test_action_values_parse_strictly(self):
        good = cards.action_value('approval', 'tk_01', 'deny')
        self.assertEqual(cards.parse_action(good), ('approval', 'tk_01', 'deny'))
        self.assertEqual(cards.parse_action(cards.action_value('question', 'r1', '2')), ('question', 'r1', '2'))
        self.assertEqual(cards.parse_action(cards.action_value('question', 'r1', 'q0_o1')), ('question', 'r1', 'q0_o1'))
        self.assertEqual(cards.parse_action(cards.action_value('question', 'r1', 'submit')), ('question', 'r1', 'submit'))
        self.assertEqual(cards.parse_action(cards.action_value('confirmation', 'c1', 'confirm')), ('confirmation', 'c1', 'confirm'))
        self.assertEqual(cards.parse_action(cards.action_value('confirmation', 'c1', 'cancel')), ('confirmation', 'c1', 'cancel'))
        self.assertEqual(cards.parse_action(cards.action_value('confirmation', 'c1', 'resume_checkpoint')), ('confirmation', 'c1', 'resume_checkpoint'))
        for value in (None, 'tk_01', {}, {'sb': 'reply', 'sid': 'x'}, dict(good, tt=2), dict(good, k='z'),
                      dict(good, c='deny_with_message'), dict(good, c='nope'), dict(good, id='a b'),
                      dict(good, extra='x'), dict(good, id=7),
                      {'tt': 1, 'k': 'c', 'id': 'c1', 'c': 'invalid'}):
            with self.subTest(value=value):
                self.assertIsNone(cards.parse_action(value))
        for args in (('approval', 'has space', 'deny'), ('approval', 'x' * 65, 'deny'), ('other', 'a', 'b')):
            with self.assertRaises(ValueError):
                cards.action_value(*args)

    def test_decluttered_header_format_single_and_multi_device_with_model(self):
        # Single device: project - session (deduped project prefix) - formatted model, NO subtitle, NO repeated host/project line!
        single = cards.completion_card({
            'title': 'SessionBoard 上下文继承与推进',
            'project': 'SessionBoard',
            'host': 'Antigravity',
            'model': 'gemini-4-neon-xhigh',
            'duration': '6 分 35 秒',
            'tokens': '12K tok',
            'summary': '全部搞定',
            'url': 'https://jofun.net/tower/x/?task=s1',
        })
        self.assert_wellformed(single)
        self.assertNotIn('subtitle', single['header'])
        self.assertEqual(single['header']['title']['content'], 'SessionBoard - 上下文继承与推进 - Gemini 4 Neon')
        first_body = single['body']['elements'][0]['text']['content']
        self.assertEqual(first_body, '已完成 · 6 分 35 秒 · 12K tok')
        self.assertNotIn('Antigravity', first_body)

        # Multi device: device - project - session - model
        multi = cards.completion_card({
            'device': '工作mac',
            'title': 'SessionBoard 上下文继承与推进',
            'project': 'SessionBoard',
            'host': 'Antigravity',
            'model': 'claude-opus-4-6',
            'duration': '1 分 12 秒',
            'summary': '完成',
        })
        self.assert_wellformed(multi)
        self.assertNotIn('subtitle', multi['header'])
        self.assertEqual(multi['header']['title']['content'], '工作mac - SessionBoard - 上下文继承与推进 - Claude Opus 4.6')

        # Model formatter handles synthetic placeholders gracefully
        self.assertEqual(cards.format_model_name('<synthetic>'), '')
        self.assertEqual(cards.format_model_name('gpt-5.4'), 'GPT-5.4')
        self.assertEqual(cards.format_model_name('gpt-5.3-codex'), 'GPT-5.3 Codex')

    def test_multi_question_interactive_decision_card_and_confirmation_card(self):
        card = cards.question_card({
            'request_id': 'q_multi1',
            'device': 'mac_mini',
            'project': 'SessionBoard',
            'title': '架构评审',
            'model': 'gemini-4-neon-high',
            'questions': [
                {
                    'id': 'q0',
                    'question': '部署方案 <at id=all></at>',
                    'multi': False,
                    'options': [
                        {'id': '0', 'label': '方案 A', 'description': '零停机'},
                        {'id': '1', 'label': '方案 B', 'description': '灰度发布'},
                    ],
                },
                {
                    'id': 'q1',
                    'question': '需要同步哪些端',
                    'multi': True,
                    'options': [
                        {'id': '0', 'label': '云端 Web'},
                        {'id': '1', 'label': '本地 App'},
                    ],
                },
            ],
            'selected': {'0': ['0'], '1': ['0', '1']},
            'url': 'https://jofun.net/tower/mini/?task=s2',
        })
        self.assert_wellformed(card)
        self.assertNotIn('subtitle', card['header'])
        self.assertEqual(card['header']['title']['content'], 'mac_mini - SessionBoard - 架构评审 - Gemini 4 Neon')
        self.assert_user_text_is_plain(card, '<at id=all>')
        vals = callback_values(card)
        choices = [v['c'] for v in vals]
        self.assertEqual(choices, ['q0_o0', 'q0_o1', 'q1_o0', 'q1_o1', 'submit'])
        texts = button_texts(card)
        self.assertIn('✓ 方案 A', texts)
        self.assertIn('✓ 云端 Web', texts)
        self.assertIn('✓ 本地 App', texts)
        self.assertIn('确认提交', texts)

        cfm = cards.confirmation_card({
            'request_id': 'cfm_1',
            'mode': 'restatement',
            'device': '工作mac',
            'project': 'SessionBoard',
            'title': '清理缓存',
            'model': 'gpt-5.4',
            'summary': '我将清理本地构建缓存并重新打包。',
            'url': 'https://jofun.net/tower/work/?task=s3',
            'state': 'pending',
        })
        self.assert_wellformed(cfm)
        self.assertEqual(cfm['header']['title']['content'], '工作mac - SessionBoard - 清理缓存 - GPT-5.4')
        self.assertEqual([v['c'] for v in callback_values(cfm)], ['confirm', 'cancel'])
        self.assertEqual(button_texts(cfm), ['确认执行', '取消本次需求', '打开会话'])

    def test_rich_markdown_readability_hierarchy_dividers_tables_and_safety(self):
        md_reply = (
            '已完成两项需求的实现与部署。\n\n'
            '---\n\n'
            '### 1. 本地上传图片「秒显示」\n\n'
            '**改动效果：**\n'
            '- **上传即预填缓存**：零网络重拉 <at id=all></at>\n'
            '- 打开 [飞书文档](https://open.feishu.cn/app) 或 [危险链接](javascript:alert(1))\n\n'
            '| 模块 | 状态 |\n'
            '| --- | --- |\n'
            '| 前端缓存 | 已上线 |\n'
            '| 飞书网关 | 运行中 |\n\n'
            '```python\n'
            + '\n'.join(f'line_{i} = {i}' for i in range(12)) + '\n'
            '```\n\n'
            '---\n\n'
            '### 2. 第二节标题\n\n'
            '> 引用说明内容\n'
        )
        card = cards.completion_card({
            'device': '工作mac',
            'project': 'SessionBoard',
            'title': 'tower建设',
            'model': 'gemini-4-neon',
            'duration': '36 秒',
            'tokens': '9.9M tok',
            'summary': md_reply,
            'url': 'https://jofun.net/tower/x/?task=s9',
        })
        self.assert_wellformed(card)
        self.assert_user_text_is_plain(card, '<at id=all>')
        elements = card['body']['elements']
        md_nodes = [e['content'] for e in elements if e.get('tag') == 'markdown']
        hr_count = sum(1 for e in elements if e.get('tag') == 'hr')
        combined_md = '\n'.join(md_nodes)

        # Native hr dividers replace raw ASCII '---'
        self.assertGreaterEqual(hr_count, 3)
        self.assertNotIn('\n---\n', combined_md)
        # Headings normalized to H4, bold & bullets & safe links preserved
        self.assertIn('#### 1. 本地上传图片「秒显示」', combined_md)
        self.assertIn('- **上传即预填缓存**：', combined_md)
        self.assertIn('[飞书文档](https://open.feishu.cn/app)', combined_md)
        self.assertNotIn('javascript:alert', combined_md)
        self.assertIn('危险链接', combined_md)
        # GFM pipe table converted to readable bullets, long code block folded cleanly
        self.assertIn('- **前端缓存**：已上线', combined_md)
        self.assertIn('代码片段较长已省略', combined_md)
        self.assertIn('> 引用说明内容', combined_md)
        # Angle tags safely escaped
        self.assertIn('&#60;at id=all&#62;', combined_md)

        # Long reply truncates cleanly at boundary with muted footer hint (never unbalanced **)
        long_md = '\n\n'.join(f'### 第 {i} 节\n\n- **要点 {i}**：这是一段完整的验证说明句子。' for i in range(1, 80))
        long_card = cards.completion_card({
            'title': '长报告',
            'summary': long_md,
            'url': 'https://jofun.net/tower/x/?task=s10',
        })
        self.assert_wellformed(long_card)
        long_raw = json.dumps(long_card, ensure_ascii=False)
        self.assertIn('点击下方「打开会话」查看完整回复', long_raw)
        for node in long_card['body']['elements']:
            if node.get('tag') == 'markdown':
                self.assertEqual(node['content'].count('**') % 2, 0)


# -- channel -----------------------------------------------------------------------------------

def card_event(event_id='ev_1', value=None, app_id=APP_ID, open_id='ou_owner01'):
    return {'schema': '2.0',
            'header': {'event_id': event_id, 'event_type': 'card.action.trigger', 'app_id': app_id,
                       'token': 'verification-token', 'create_time': '1'},
            'event': {'operator': {'open_id': open_id}, 'token': 'c-update-token',
                      'action': {'tag': 'button', 'value': value if value is not None
                                 else cards.action_value('approval', 'tk_01', 'allow_once')},
                      'context': {'open_message_id': 'om_card', 'open_chat_id': 'oc_chat1'}}}


class RecordingApi:
    def __init__(self):
        self.calls = []

    def send_card(self, id_type, rid, card, key=None):
        self.calls.append(('card', id_type, rid, card, key))
        return 'om_%d' % len(self.calls)

    def send_text(self, id_type, rid, text, key=None):
        self.calls.append(('text', id_type, rid, text, key))
        return 'om_%d' % len(self.calls)

    def update_card(self, message_id, card):
        self.calls.append(('update', message_id, card))


class FakeLongConn:
    def __init__(self, on_card_action):
        self.on_card_action = on_card_action
        self.started = self.stopped = False
        self.state = 'connected'
        self.last_error = ''

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def status(self):
        return {'state': self.state}


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.config = FeishuConfig(APP_ID, APP_SECRET, Recipient('open_id', 'ou_owner01'))
        self.api = RecordingApi()
        self.conns = []

        def factory(on_card_action):
            conn = FakeLongConn(on_card_action)
            self.conns.append(conn)
            return conn
        self.channel = FeishuChannel(self.config, api=self.api, longconn_factory=factory)

    def test_is_a_notification_channel(self):
        self.assertIsInstance(self.channel, NotificationChannel)
        self.assertEqual(self.channel.name, 'feishu')
        self.assertNotIn(APP_SECRET, repr(self.channel))

    def test_deliver_and_update(self):
        delivery = self.channel.deliver(Notice('approval', {'ticket': TICKET, 'url': 'https://example.com/'}), 'k1')
        self.assertEqual(delivery, Delivery('feishu', 'om_1'))
        kind, id_type, rid, card, key = self.api.calls[0]
        self.assertEqual((kind, id_type, rid, key), ('card', 'open_id', 'ou_owner01', 'k1'))
        self.assertEqual(card, cards.approval_card(TICKET, url='https://example.com/'))
        self.channel.deliver(Notice('text', {'text': 'plain'}))
        self.assertEqual(self.api.calls[1][:4], ('text', 'open_id', 'ou_owner01', 'plain'))
        self.channel.update(delivery, Notice('approval', {'ticket': dict(TICKET, state='denied')}))
        self.assertEqual(self.api.calls[2][0:2], ('update', 'om_1'))
        with self.assertRaises(ValueError):
            self.channel.update(Delivery('wecom', 'x'), Notice('text', {'text': 'x'}))

    def test_click_becomes_an_action_and_the_reply_updates_the_card(self):
        seen = []

        def on_action(action):
            seen.append(action)
            return ActionReply('已批准', 'success', Notice('approval', {'ticket': dict(TICKET, state='approved',
                                                                                     decision='allow_once')}))
        self.channel.listen(on_action)
        conn = self.conns[0]
        self.assertTrue(conn.started)
        response = conn.on_card_action(card_event())
        self.assertEqual(seen, [Action('feishu', 'ev_1', 'approval', 'tk_01', 'allow_once', 'ou_owner01',
                                       'oc_chat1', Delivery('feishu', 'om_card'))])
        self.assertEqual(response['toast'], {'type': 'success', 'content': '已批准'})
        self.assertEqual(response['card']['type'], 'raw')
        self.assertEqual(callback_values(response['card']['data']), [])
        self.channel.close()
        self.assertTrue(conn.stopped)

    def test_foreign_clicks_and_failing_handlers(self):
        self.channel.listen(lambda action: 1 / 0)
        conn = self.conns[0]
        self.assertIsNone(conn.on_card_action(card_event(value={'sb': 'reply', 'sid': 'x'})))
        self.assertIsNone(action_from_event({'header': 'junk'}))
        response = conn.on_card_action(card_event())
        self.assertEqual(response, {'toast': {'type': 'error', 'content': '处理失败，请到看板查看'}})

    def test_handler_returning_nothing_answers_nothing(self):
        self.channel.listen(lambda action: None)
        self.assertIsNone(self.conns[0].on_card_action(card_event()))

    def test_without_websockets(self):
        blocked = {'websockets': None, 'websockets.sync': None, 'websockets.sync.client': None}
        with patch.dict(sys.modules, blocked):
            self.assertFalse(websockets_available())
            channel = FeishuChannel(self.config, api=self.api)
            status = channel.status()
            self.assertTrue(status.available)
            self.assertFalse(status.actions)
            self.assertIn('websockets', status.reason)
            with self.assertRaises(FeishuUnavailable):
                channel.listen(lambda action: None)
            with self.assertRaises(FeishuUnavailable):
                LongConnectionClient(self.config).start()
            # Sending does not need it.
            self.assertEqual(channel.deliver(Notice('text', {'text': 'x'})).message_id, 'om_1')


# -- long connection over a fake socket ---------------------------------------------------------

CLOSE = object()


class FakeConn:
    def __init__(self):
        self.inbox = queue.Queue()
        self.sent = queue.Queue()
        self.closed = threading.Event()

    def send(self, data):
        if self.closed.is_set():
            raise lc.ConnectionLost('closed')
        self.sent.put(data)

    def recv(self, timeout):
        if self.closed.is_set():
            raise lc.ConnectionLost('closed')
        try:
            item = self.inbox.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is CLOSE:
            self.closed.set()
            raise lc.ConnectionLost('closed by peer')
        return item

    def close(self):
        self.closed.set()

    def frames(self, timeout=3.0, skip_pings=True):
        """Next sent frame (decoded)."""
        end = time.monotonic() + timeout
        while True:
            frame = decode_frame(self.sent.get(timeout=max(end - time.monotonic(), 0.01)))
            if skip_pings and frame.method == 0 and frame.header('type') == 'ping':
                continue
            return frame


class FakeConnector:
    def __init__(self, *plan):
        self.plan = list(plan)
        self.urls = []
        self.lock = threading.Lock()

    def connect(self, url, timeout):
        with self.lock:
            self.urls.append(url)
            item = self.plan.pop(0) if self.plan else FakeConn()
        if isinstance(item, Exception):
            raise item
        return item


ENDPOINT_PATH = '/callback/ws/endpoint'
FAST_CONFIG = {'PingInterval': 1, 'ReconnectCount': -1, 'ReconnectInterval': 1, 'ReconnectNonce': 0}


def endpoint_ok(device='dev1', config=None):
    return (200, {'code': 0, 'msg': 'ok', 'data': {
        'URL': 'wss://ws.example.invalid/ws/v2?device_id=%s&service_id=7&access_key=opaque' % device,
        'ClientConfig': dict(FAST_CONFIG, **(config or {}))}})


def data_frame(payload, message_id='msg1', total=1, seq=0, kind='event', seq_id=11):
    return Frame(seq_id=seq_id, log_id=22, service=7, method=1,
                 headers=[('type', kind), ('message_id', message_id), ('sum', str(total)), ('seq', str(seq)),
                          ('trace_id', 'trace1')], payload=payload)


def decode_reply(frame):
    body = json.loads(frame.payload)
    data = json.loads(base64.b64decode(body['data'])) if 'data' in body else None
    return body['code'], data


class LongConnCase(unittest.TestCase):
    def setUp(self):
        self.platform = FakePlatform()
        self.addCleanup(self.platform.close)
        self.platform.route('POST', ENDPOINT_PATH, endpoint_ok())
        self.config = FeishuConfig(APP_ID, APP_SECRET, open_base=self.platform.base)
        self.states = []
        self.calls = []

    def start(self, connector, on_card_action=None, **kw):
        kw.setdefault('handler_deadline', 1.0)
        kw.setdefault('reconnect_base', 0.05)
        kw.setdefault('pong_grace', 0.5)
        kw.setdefault('poll', 0.05)
        kw.setdefault('rng', lambda: 0.0)
        client = LongConnectionClient(self.config, on_card_action=on_card_action, connector=connector,
                                      on_state=lambda state, error: self.states.append(state), timeout=3, **kw)
        client.start()
        self.addCleanup(client.stop)
        return client

    def handler(self, result=None):
        def on_card_action(event):
            self.calls.append(event)
            return result
        return on_card_action


class LongConnTests(LongConnCase):
    def test_endpoint_request_and_client_config(self):
        conn = FakeConn()
        client = self.start(FakeConnector(conn))
        wait_until(lambda: client.state == 'connected')
        call = self.platform.calls('POST', ENDPOINT_PATH)[0]
        self.assertEqual(call['json'], {'AppID': APP_ID, 'AppSecret': APP_SECRET})
        self.assertEqual(call['headers']['locale'], 'zh')
        self.assertEqual(client.client_config, FAST_CONFIG)
        self.assertEqual(client.conn_id, 'dev1')
        self.assertNotIn(APP_SECRET, repr(client) + json.dumps(client.status()))

    def test_ping_right_away_then_every_interval(self):
        conn = FakeConn()
        self.start(FakeConnector(conn))
        first = conn.frames(skip_pings=False)
        self.assertEqual((first.method, first.service, first.header('type')), (0, 7, 'ping'))
        started = time.monotonic()
        second = conn.frames(skip_pings=False, timeout=3)
        self.assertEqual(second.header('type'), 'ping')
        self.assertGreater(time.monotonic() - started, 0.7)

    def test_pong_updates_the_client_config(self):
        conn = FakeConn()
        client = self.start(FakeConnector(conn))
        conn.frames(skip_pings=False)
        conn.inbox.put(Frame(service=7, method=0, headers=[('type', 'pong')],
                             payload=json.dumps({'PingInterval': 3, 'ReconnectCount': 5}).encode()).encode())
        wait_until(lambda: client.client_config['PingInterval'] == 3)
        self.assertEqual(client.client_config['ReconnectCount'], 5)

    def test_card_callback_is_answered_with_the_handler_result(self):
        conn = FakeConn()
        result = {'toast': {'type': 'success', 'content': '好'}}
        self.start(FakeConnector(conn), self.handler(result))
        conn.inbox.put(data_frame(json.dumps(card_event()).encode()).encode())
        reply = conn.frames()
        self.assertEqual((reply.seq_id, reply.log_id, reply.service, reply.method), (11, 22, 7, 1))
        self.assertEqual(reply.header('message_id'), 'msg1')
        self.assertEqual(reply.header('trace_id'), 'trace1')
        self.assertGreaterEqual(int(reply.header('biz_rt')), 0)
        self.assertEqual(decode_reply(reply), (200, result))
        self.assertEqual(self.calls[0]['event']['context']['open_message_id'], 'om_card')

    def test_fragments_are_reassembled_in_order(self):
        conn = FakeConn()
        self.start(FakeConnector(conn), self.handler({'toast': {'type': 'info', 'content': 'ok'}}))
        payload = json.dumps(card_event('ev_frag')).encode()
        parts = [payload[:40], payload[40:90], payload[90:]]
        for seq in (2, 0, 1):
            conn.inbox.put(data_frame(parts[seq], 'big', 3, seq).encode())
        reply = conn.frames()
        self.assertEqual(decode_reply(reply)[0], 200)
        self.assertEqual(self.calls[0]['header']['event_id'], 'ev_frag')
        self.assertEqual(len(self.calls), 1)

    def test_incomplete_or_bad_fragments_are_dropped(self):
        conn = FakeConn()
        client = self.start(FakeConnector(conn), self.handler())
        payload = json.dumps(card_event()).encode()
        conn.inbox.put(data_frame(payload[:10], 'half', 2, 0).encode())
        conn.inbox.put(data_frame(payload, 'oob', 2, 5).encode())
        conn.inbox.put(data_frame(payload, 'huge', 100000, 0).encode())
        conn.inbox.put(data_frame(json.dumps(card_event('ev_after')).encode()).encode())
        conn.frames()
        self.assertEqual([c['header']['event_id'] for c in self.calls], ['ev_after'])
        self.assertIn('half', client._fragments)
        client._clock = lambda: time.monotonic() + 10
        client._combine('other', 2, 0, b'x')
        self.assertNotIn('half', client._fragments)

    def test_duplicate_events_run_the_handler_once(self):
        conn = FakeConn()
        result = {'toast': {'type': 'info', 'content': 'once'}}
        self.start(FakeConnector(conn), self.handler(result))
        frame = data_frame(json.dumps(card_event('ev_dup')).encode())
        conn.inbox.put(frame.encode())
        first = conn.frames()
        conn.inbox.put(frame.encode())
        second = conn.frames()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(decode_reply(first), decode_reply(second))

    def test_slow_handler_gets_the_late_reply_in_time(self):
        conn = FakeConn()
        release = threading.Event()

        def slow(event):
            release.wait(5)
            return {'toast': {'type': 'success', 'content': 'too late'}}
        self.addCleanup(release.set)
        self.start(FakeConnector(conn), slow, handler_deadline=0.2)
        started = time.monotonic()
        conn.inbox.put(data_frame(json.dumps(card_event()).encode()).encode())
        reply = conn.frames()
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(decode_reply(reply), (200, lc.LATE_REPLY))

    def test_failing_handler_answers_500(self):
        conn = FakeConn()

        runs = []

        def broken(event):
            runs.append(1)
            raise RuntimeError('boom ' + APP_SECRET)
        self.start(FakeConnector(conn), broken)
        frame = data_frame(json.dumps(card_event()).encode()).encode()
        with self.assertLogs('tatai.integrations.feishu', 'WARNING') as logs:
            conn.inbox.put(frame)
            reply = conn.frames()
        self.assertEqual(decode_reply(reply), (500, None))
        self.assertNotIn(APP_SECRET, '\n'.join(logs.output))
        conn.inbox.put(frame)  # a redelivery after a failure runs the handler again
        self.assertEqual(decode_reply(conn.frames()), (500, None))
        self.assertEqual(len(runs), 2)

    def test_other_events_and_foreign_apps(self):
        conn = FakeConn()
        events = []
        client = self.start(FakeConnector(conn), self.handler({'toast': {'type': 'info', 'content': 'x'}}))
        client.on_event = lambda event_type, event: events.append(event_type)
        other = {'schema': '2.0', 'header': {'event_id': 'ev_msg', 'event_type': 'im.message.receive_v1',
                                             'app_id': APP_ID}, 'event': {}}
        conn.inbox.put(data_frame(json.dumps(other).encode(), seq_id=1).encode())
        self.assertEqual(decode_reply(conn.frames()), (200, None))
        self.assertEqual(events, ['im.message.receive_v1'])
        conn.inbox.put(data_frame(json.dumps(card_event('ev_x', app_id='cli_someoneelse')).encode(), seq_id=2).encode())
        self.assertEqual(decode_reply(conn.frames()), (200, None))
        conn.inbox.put(data_frame(b'not json', seq_id=3).encode())
        self.assertEqual(decode_reply(conn.frames()), (200, None))
        self.assertEqual(self.calls, [])

    def test_non_event_and_garbage_frames_are_ignored(self):
        conn = FakeConn()
        client = self.start(FakeConnector(conn), self.handler())
        conn.inbox.put(data_frame(json.dumps(card_event('ev_card')).encode(), kind='card').encode())
        conn.inbox.put(b'\x0b\x0c garbage')
        conn.inbox.put('a text message')
        conn.inbox.put(Frame(method=9).encode())
        conn.inbox.put(data_frame(json.dumps(card_event('ev_real')).encode()).encode())
        conn.frames()
        self.assertEqual([c['header']['event_id'] for c in self.calls], ['ev_real'])
        self.assertEqual(client.state, 'connected')

    def test_reconnects_after_the_peer_closes(self):
        first, second = FakeConn(), FakeConn()
        self.platform.route('POST', ENDPOINT_PATH, endpoint_ok('dev1'), endpoint_ok('dev2'))
        client = self.start(FakeConnector(first, second), self.handler())
        wait_until(lambda: client.conn_id == 'dev1')
        first.inbox.put(CLOSE)
        wait_until(lambda: client.conn_id == 'dev2' and client.state == 'connected')
        self.assertEqual(client.connections, 2)
        self.assertEqual(len(self.platform.calls('POST', ENDPOINT_PATH)), 2)
        self.assertIn('reconnecting', self.states)
        second.inbox.put(data_frame(json.dumps(card_event()).encode()).encode())
        self.assertEqual(decode_reply(second.frames())[0], 200)

    def test_silence_beyond_the_read_deadline_reconnects(self):
        first, second = FakeConn(), FakeConn()
        client = self.start(FakeConnector(first, second), pong_grace=0.2)
        wait_until(lambda: client.connections == 1)
        started = time.monotonic()
        wait_until(lambda: client.connections == 2, timeout=6)
        self.assertGreater(time.monotonic() - started, 1.5)  # 2 x PingInterval(1s) + grace
        self.assertTrue(first.closed.is_set())

    def test_endpoint_busy_is_retried_and_credentials_errors_are_fatal(self):
        self.platform.route('POST', ENDPOINT_PATH, (200, {'code': 1, 'msg': 'system busy'}), endpoint_ok())
        client = self.start(FakeConnector(FakeConn()))
        wait_until(lambda: client.state == 'connected')
        self.platform.route('POST', ENDPOINT_PATH, (200, {'code': 1000040344, 'msg': 'invalid app ' + APP_SECRET}))
        connector = FakeConnector()
        bad = self.start(connector)
        wait_until(lambda: bad.state == 'failed')
        self.assertEqual(connector.urls, [])
        self.assertIn('App ID', bad.last_error)
        self.assertNotIn(APP_SECRET, bad.last_error)
        wait_until(lambda: not bad._thread.is_alive())

    def test_endpoint_http_errors_are_retried(self):
        self.platform.route('POST', ENDPOINT_PATH, (502, b'gateway'), (200, b'not json'), endpoint_ok())
        client = self.start(FakeConnector(FakeConn()))
        wait_until(lambda: client.state == 'connected')
        self.assertEqual(len(self.platform.calls('POST', ENDPOINT_PATH)), 3)

    def test_handshake_rejections(self):
        limit = lc.HandshakeRejected(514, {'Handshake-Status': '514', 'Handshake-Msg': 'too many',
                                           'Handshake-Autherrcode': '1000040350'})
        client = self.start(FakeConnector(limit))
        wait_until(lambda: client.state == 'failed')
        self.assertIn('50', client.last_error)
        forbidden = self.start(FakeConnector(lc.HandshakeRejected(403, {'handshake-status': '403'})))
        wait_until(lambda: forbidden.state == 'failed')
        other = lc.HandshakeRejected(514, {'handshake-status': '514', 'handshake-autherrcode': '1'})
        retry = self.start(FakeConnector(other, FeishuTransportError('net'), FakeConn()))
        wait_until(lambda: retry.state == 'connected')
        self.assertEqual(retry.connections, 1)

    def test_reconnect_count_is_honoured(self):
        self.platform.route('POST', ENDPOINT_PATH, endpoint_ok(config={'ReconnectCount': 2}))
        connector = FakeConnector(*[FeishuTransportError('down')] * 5)
        client = self.start(connector)
        wait_until(lambda: client.state == 'failed')
        self.assertEqual(len(connector.urls), 3)  # the first try plus two reconnects
        self.assertIn('2', client.last_error)

    def test_reconnect_delay_schedule(self):
        client = LongConnectionClient(self.config, connector=FakeConnector(), rng=lambda: 1.0, reconnect_base=5)
        client.client_config.update({'ReconnectNonce': 30, 'ReconnectInterval': 120})
        delays = [client._reconnect_delay(n) for n in range(1, 8)]
        self.assertEqual(delays, [30, 5, 10, 20, 40, 80, 120])
        client._rng = lambda: 0.0
        self.assertEqual(client._reconnect_delay(1), 0)
        self.assertEqual(client._reconnect_delay(2), 3.75)

    def test_stop_ends_the_thread(self):
        conn = FakeConn()
        client = self.start(FakeConnector(conn))
        wait_until(lambda: client.state == 'connected')
        client.stop()
        self.assertFalse(client._thread.is_alive())
        self.assertEqual(client.state, 'stopped')
        self.assertTrue(conn.closed.is_set())


# -- long connection over a real WebSocket (loopback) -------------------------------------------

@requires_websockets
class RealWebSocketTests(LongConnCase):
    def serve(self, handler):
        from websockets.sync.server import serve
        server = serve(handler, '127.0.0.1', 0, compression=None)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        port = server.socket.getsockname()[1]
        url = 'ws://127.0.0.1:%d/ws?device_id=real%%d&service_id=9' % port
        counter = iter(range(1, 100))
        self.platform.route('POST', ENDPOINT_PATH, lambda record: (200, {'code': 0, 'data': {
            'URL': url % next(counter), 'ClientConfig': FAST_CONFIG}}))

    def test_callback_round_trip_and_reconnect(self):
        replies = queue.Queue()

        def handler(ws):
            ping = decode_frame(ws.recv(timeout=5))
            replies.put(('ping', ping.service, ping.header('type')))
            payload = json.dumps(card_event('ev_real_%s' % ws.request.path)).encode()
            ws.send(data_frame(payload[:30], 'm', 2, 0).encode())
            ws.send(data_frame(payload[30:], 'm', 2, 1).encode())
            while True:
                frame = decode_frame(ws.recv(timeout=5))
                if frame.method == 1:
                    replies.put(('reply', decode_reply(frame)))
                    break
            ws.close()  # the client must reconnect
        self.serve(handler)
        result = {'toast': {'type': 'success', 'content': '已批准'}}
        client = self.start(lc.WebsocketsConnector(), self.handler(result))
        self.assertEqual(replies.get(timeout=5), ('ping', 9, 'ping'))
        self.assertEqual(replies.get(timeout=5), ('reply', (200, result)))
        self.assertEqual(replies.get(timeout=5)[0], 'ping')  # second connection
        self.assertEqual(replies.get(timeout=5), ('reply', (200, result)))
        wait_until(lambda: client.connections >= 2)

    def test_handshake_rejection_from_a_real_server(self):
        from websockets.http11 import Response
        from websockets.datastructures import Headers
        from websockets.sync.server import serve

        def refuse(connection, request):
            return Response(403, 'Forbidden', Headers([('Handshake-Status', '403'), ('Handshake-Msg', 'no'),
                                                       ('Content-Length', '0')]), b'')
        server = serve(lambda ws: None, '127.0.0.1', 0, process_request=refuse)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        port = server.socket.getsockname()[1]
        with self.assertRaises(lc.HandshakeRejected) as ctx:
            lc.WebsocketsConnector().connect('ws://127.0.0.1:%d/ws' % port, 3)
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.headers['handshake-status'], '403')
        with self.assertRaises(FeishuTransportError):
            lc.WebsocketsConnector().connect('ws://127.0.0.1:%d/ws' % free_port(), 3)


if __name__ == '__main__':
    unittest.main()
