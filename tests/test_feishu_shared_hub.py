"""End-to-end integration tests for the centralized Shared Feishu Bot Gateway (RelayFeishuHub + RelayFeishuChannel):
- Zero App ID / App Secret on desktop clients;
- 6-digit binding code via Feishu `im.message.receive_v1` event;
- Email / open_id one-click confirmation card via `card.action.trigger`;
- Strict per-agent message & callback isolation across multiple desktop users;
- Deep links preserving `/tower/<custom_slug>/?task=<sid>`;
- Two-way approval card clicks routed back over `/tower/v1/feishu-agent` within the Feishu callback window;
- Remote principal 403 enforcement on `/api/feishu/bind-code`, `/api/feishu/bind-target`, `/api/feishu/unbind`.
"""

import asyncio
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import antigravity_sessions as agy_sessions
import antigravity_statusline
import claude_statusline
import confirmation_gate
import folder_picker
import session_hosts

from tatai import paths
from tatai.core import board as core_board
from tatai.core.approvals import model as apr_model
from tatai.hosts.antigravity import app as antigravity_app
from tatai.integrations.feishu.config import FeishuConfig, Secret
from tatai.integrations.feishu.longconn import LongConnectionClient
from tatai.remote import crypto_available
from tatai.remote.feishu_hub import RelayFeishuHub
from tatai.remote.identity_store import IdentityStore
from tatai.remote.link import websockets_available
from tatai.remote.relay_server import RelayServer
from tatai.remote import settings as remote_settings
from tatai.web import handler as web_handler
from tests.test_feishu_channel import (
    APP_ID,
    APP_SECRET,
    ENDPOINT_PATH,
    MSG_PATH,
    TOKEN_PATH,
    FakeConn,
    FakeConnector,
    FakePlatform,
    callback_values,
    card_event,
    data_frame,
    decode_reply,
    endpoint_ok,
    sent_ok,
    token_ok,
    wait_until,
)

DEPS = crypto_available() and websockets_available()
requires_deps = unittest.skipUnless(DEPS, 'cryptography or websockets unavailable')

if DEPS:
    from tests.test_relay_connector import free_port


def _push_text_message(conn, text, *, open_id='ou_alice01', event_id='ev_msg_1'):
    event = {
        'schema': '2.0',
        'header': {
            'event_id': event_id,
            'event_type': 'im.message.receive_v1',
            'app_id': APP_ID,
        },
        'event': {
            'sender': {
                'sender_type': 'user',
                'sender_id': {'open_id': open_id},
            },
            'message': {
                'message_id': 'om_in_' + event_id,
                'message_type': 'text',
                'content': json.dumps({'text': text}, ensure_ascii=False),
            },
        },
    }
    payload = json.dumps(event, ensure_ascii=False).encode('utf-8')
    conn.inbox.put(data_frame(payload, message_id='m_' + event_id).encode())
    return decode_reply(conn.frames(timeout=4.0))


def _push_card_click(conn, value, *, operator='ou_alice01', message_id='om_1', event_id='ev_clk_1'):
    event = card_event(event_id=event_id, value=value, open_id=operator)
    event['event']['context']['open_message_id'] = message_id
    payload = json.dumps(event, ensure_ascii=False).encode('utf-8')
    conn.inbox.put(data_frame(payload, message_id='m_' + event_id).encode())
    return decode_reply(conn.frames(timeout=4.0))


@requires_deps
class SharedFeishuHubTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        self.data_a = self.root / 'data_a'
        self.data_a.mkdir(mode=0o700)
        self.data_b = self.root / 'data_b'
        self.data_b.mkdir(mode=0o700)
        self.workspace = self.home / 'projects' / 'tower-demo'
        self.workspace.mkdir(parents=True)

        # 1. Fake Feishu Open Platform HTTP + WS long connection for RelayFeishuHub
        self.platform = FakePlatform()
        self.addCleanup(self.platform.close)
        self._msg_seq = 0
        self.platform.route('POST', TOKEN_PATH, token_ok())
        self.platform.route('POST', MSG_PATH, self._next_sent_ok)
        self.platform.route('POST', ENDPOINT_PATH, endpoint_ok())
        self.hub_conn = FakeConn()

        bot_cfg = FeishuConfig(
            app_id=APP_ID,
            app_secret=Secret(APP_SECRET),
            domain='feishu',
            open_base=self.platform.base,
            accounts_base=self.platform.base,
        )
        self.hub_state_file = self.root / 'relay-state' / 'feishu-state.json'
        self.feishu_hub = RelayFeishuHub(
            bot_cfg,
            bot_name='Tower',
            state_file=self.hub_state_file,
            longconn_factory=lambda **kw: LongConnectionClient(
                bot_cfg,
                connector=FakeConnector(self.hub_conn),
                poll=0.02,
                reconnect_base=0.05,
                **kw,
            ),
        )

        # 2. Start local RelayServer with RelayFeishuHub attached
        self.relay_port = free_port()
        self.relay_host = f'127.0.0.1:{self.relay_port}'
        self.relay_url = f'http://{self.relay_host}/tower'
        self.relay_loop = asyncio.new_event_loop()
        self.relay_thread = threading.Thread(target=self.relay_loop.run_forever, daemon=True)
        self.relay_thread.start()
        self.relay_server = RelayServer(
            listen_host='127.0.0.1',
            listen_port=self.relay_port,
            relay_hosts=(self.relay_host,),
            feishu_hub=self.feishu_hub,
        )
        asyncio.run_coroutine_threadsafe(self.relay_server.start(), self.relay_loop).result(10)
        self.addCleanup(self._stop_relay)
        wait_until(lambda: self.feishu_hub.public_health()['longconn_state'] == 'connected')

        # 3. Isolate Board A paths & start HTTP server
        patches = [
            patch.object(paths, 'DATA_DIR', self.data_a),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data_a / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data_a / 'antigravity-plan-usage.json'),
            patch.object(paths, 'READ_MARKERS_FILE', self.data_a / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data_a / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data_a / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data_a / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data_a / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data_a / 'uploads' / '.drafts'),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(session_hosts, 'DATA_DIR', self.data_a),
            patch.object(session_hosts, 'DB', self.data_a / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data_a),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data_a / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data_a / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data_a / '.confirmation.lock'),
            patch.object(agy_sessions, 'GEMINI_HOME', self.home / '.gemini'),
            patch.object(folder_picker, 'HOME', self.home),
            patch.object(Path, 'home', return_value=self.home),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        remote_settings.save_remote_settings(
            {
                'enabled': True,
                'relay_url': self.relay_url,
                'agent_name': 'Alice MacBook',
                'custom_slug': 'alice',
                'access_pin': '123456',
            },
            self.data_a,
            allow_insecure_loopback=True,
        )

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.board.auth.enforce = True
        self.port = self.board.server_port
        self.origin = f'http://127.0.0.1:{self.port}'
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)

        self.board.set_relay_runtime_options(allow_insecure_loopback=True)
        self.board.set_feishu_runtime_options(
            shared_relay_url=self.relay_url,
            shared_allow_insecure_loopback=True,
            scan_interval=0.05,
            reconnect_base=0.1,
        )
        self.server_thread = threading.Thread(
            target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True
        )
        self.server_thread.start()
        self.addCleanup(self.board.stop_feishu)
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)
        self.cookie = self._bootstrap_cookie()

    def _stop_relay(self):
        try:
            asyncio.run_coroutine_threadsafe(self.relay_server.stop(), self.relay_loop).result(10)
        finally:
            self.relay_loop.call_soon_threadsafe(self.relay_loop.stop)
            self.relay_thread.join(5)
            if not self.relay_thread.is_alive():
                self.relay_loop.close()

    def _next_sent_ok(self, record):
        self._msg_seq += 1
        mid = f'om_shared_{self._msg_seq}'
        self.platform.route('PATCH', f'{MSG_PATH}/{mid}', (200, {'code': 0, 'msg': 'ok'}))
        return sent_ok(mid)

    def _bootstrap_cookie(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            ticket = self.board.auth.issue_bootstrap_ticket()
            conn.request('GET', '/auth/bootstrap?ticket=' + ticket, headers={'Host': f'127.0.0.1:{self.port}'})
            resp = conn.getresponse()
            resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return hdrs['set-cookie'].split(';', 1)[0]
        finally:
            conn.close()

    def api(self, method, path, body=None, *, remote=False):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        headers = {'Host': f'127.0.0.1:{self.port}'}
        if remote:
            headers['X-Tatai-Principal'] = 'remote-device'
            headers['X-Tatai-Device-Id'] = 'A' * 43
            headers['X-Tatai-Connector-Token'] = self.board.connector_token
        else:
            headers['Cookie'] = self.cookie
            if method in ('POST', 'PUT'):
                headers['Origin'] = self.origin
        payload = None
        if body is not None:
            payload = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
            headers['Content-Length'] = str(len(payload))
        try:
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, (json.loads(raw.decode('utf-8')) if raw else None), raw
        finally:
            conn.close()

    def test_shared_bot_bind_code_email_bind_isolation_and_two_way_approval(self):
        # 0. Authenticated remote device CAN access shared Feishu settings & status over E2EE
        st_rem, cfg_rem, _ = self.api('GET', '/api/feishu/settings', remote=True)
        self.assertEqual(st_rem, 200)
        self.assertEqual(cfg_rem['mode'], 'shared')

        # 1. Default settings use mode == 'shared' with zero App ID / App Secret
        st, cfg, raw = self.api('GET', '/api/feishu/settings')
        self.assertEqual(st, 200)
        self.assertEqual(cfg['mode'], 'shared')
        self.assertEqual(cfg['app_id'], '')
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)

        # 2. Request 6-digit binding code from Board A -> auto-enables shared channel & connects to RelayFeishuHub
        st, bind_res, raw = self.api('POST', '/api/feishu/bind-code', {})
        self.assertEqual(st, 200, bind_res)
        self.assertTrue(bind_res['ok'])
        code = bind_res['code']
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())
        self.assertEqual(bind_res['bot_name'], 'Tower')
        self.assertNotIn(APP_SECRET.encode('utf-8'), raw)

        # 3. Alice sends the 6-digit code to the Tower bot in Feishu -> binds Board A <-> ou_alice01!
        ack_code, _ = _push_text_message(self.hub_conn, f'{code[:3]} {code[3:]}', open_id='ou_alice01', event_id='ev_bind_a')
        self.assertEqual(ack_code, 200)
        wait_until(lambda: self.board.feishu_status().get('shared_bound') is True)
        st, status_a, _ = self.api('GET', '/api/feishu/status')
        self.assertEqual(st, 200)
        self.assertEqual(status_a['mode'], 'shared')
        self.assertTrue(status_a['shared_bound'])
        self.assertEqual(status_a['shared_open_id'], 'ou_alice01')
        self.assertEqual(status_a['recipient'], {'type': 'open_id', 'id': 'ou_alice01'})

        # Green confirmation card was sent to ou_alice01
        sends = self.platform.calls('POST', MSG_PATH)
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]['query']['receive_id_type'], ['open_id'])
        self.assertEqual(sends[0]['json']['receive_id'], 'ou_alice01')
        self.assertIn('Alice MacBook', sends[0]['json']['content'])

        # 4. Second user (Bob) connects a separate RelayFeishuChannel and binds via email confirmation card
        from tatai.integrations.feishu.relay_channel import RelayFeishuChannel
        bob_identity = IdentityStore(self.data_b).load_or_create()
        bob_ch = RelayFeishuChannel(
            relay_url=self.relay_url,
            identity=bob_identity,
            agent_name='Bob Studio',
            allow_insecure_loopback=True,
        )
        bob_ch.start()
        self.addCleanup(bob_ch.stop)
        wait_until(lambda: bob_ch.state == 'connected')
        bob_bind = bob_ch.bind_by_identifier('email', 'bob@example.com')
        self.assertTrue(bob_bind['ok'])
        sends = self.platform.calls('POST', MSG_PATH)
        self.assertEqual(len(sends), 2)
        self.assertEqual(sends[1]['query']['receive_id_type'], ['email'])
        bob_card = json.loads(sends[1]['json']['content'])
        bob_btn_val = callback_values(bob_card)[0]
        self.assertIn('tt_bind', bob_btn_val)

        clk_code, clk_reply = _push_card_click(
            self.hub_conn, bob_btn_val, operator='ou_bob99', message_id='om_shared_2', event_id='ev_bind_b'
        )
        self.assertEqual(clk_code, 200)
        self.assertEqual(clk_reply['toast']['type'], 'success')
        wait_until(lambda: bob_ch.bound and bob_ch.open_id == 'ou_bob99')

        # 5. Board A opens an approval ticket -> delivered ONLY to ou_alice01 with /tower/alice/?task=<sid> deep link!
        release_send = threading.Event()
        self.addCleanup(release_send.set)

        def delayed_send_reply(request):
            if not release_send.wait(timeout=4):
                return 500, {'code': 1, 'msg': 'test did not release the send response'}
            return self._next_sent_ok(request)

        self.platform.route('POST', MSG_PATH, delayed_send_reply)
        sid = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid,
                'provider': 'claude',
                'native_session_id': sid,
                'title': '部署共享飞书网关',
                'cwd': str(self.workspace),
                'project_name': 'tower-demo',
                'status': 'running',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
                'origin': 'cli',
                'endpoint': 'claude_cli',
            }
        decisions = []
        ticket = self.board.approvals.open(
            session_id=sid,
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='pytest -q',
            summary='运行共享网关测试',
            detail={'command': 'pytest -q', 'cwd': str(self.workspace)},
            options=[apr_model.ALLOW_ONCE, apr_model.DENY],
            on_decide=decisions.append,
        )
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 3)
        apr_send = self.platform.calls('POST', MSG_PATH)[2]
        self.assertEqual(apr_send['json']['receive_id'], 'ou_alice01')
        apr_card_raw = apr_send['json']['content']
        self.assertIn(f'/tower/alice/?task={sid}', apr_card_raw)
        apr_card = json.loads(apr_card_raw)
        allow_val = next(v for v in callback_values(apr_card) if v.get('c') == 'allow_once')

        # 6. Cross-tenant isolation: Bob (ou_bob99) CANNOT click Alice's approval card!
        message_ready = self.feishu_hub._message_ready
        wait_for_owner = message_ready.wait_for

        def release_after_early_click(predicate, timeout):
            self.assertNotIn('om_shared_3', self.feishu_hub._messages)
            release_send.set()
            return wait_for_owner(predicate, timeout)

        try:
            with patch.object(message_ready, 'wait_for', side_effect=release_after_early_click) as awaited:
                bad_code, bad_reply = _push_card_click(
                    self.hub_conn, allow_val, operator='ou_bob99', message_id='om_shared_3', event_id='ev_cross_bad'
                )
                awaited.assert_called_once()
        finally:
            release_send.set()
        self.assertEqual(bad_code, 200)
        self.assertEqual(bad_reply['toast']['type'], 'error')
        self.assertEqual(decisions, [])

        # 7. Alice (ou_alice01) clicks Allow Once -> routed over /tower/v1/feishu-agent -> ticket decided & card updated inline!
        ok_code, ok_reply = _push_card_click(
            self.hub_conn, allow_val, operator='ou_alice01', message_id='om_shared_3', event_id='ev_alice_ok'
        )
        self.assertEqual(ok_code, 200)
        self.assertEqual(ok_reply['toast']['type'], 'success')
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].decision, apr_model.ALLOW_ONCE)
        self.assertEqual(decisions[0].decided_by.get('via'), 'feishu')
        self.assertEqual(decisions[0].decided_by.get('device_id'), 'ou_alice01')

        # 8. Unbind from Board A -> clears binding on both hub and Board A
        st, unbind_res, _ = self.api('POST', '/api/feishu/unbind', {})
        self.assertEqual(st, 200)
        self.assertTrue(unbind_res['ok'])
        self.assertFalse(unbind_res['status']['shared_bound'])

    def test_multi_device_bound_to_same_user_toggles_device_prefix_dynamically(self):
        # 1. Bind Board A ('Alice MacBook') to ou_alice01 -> bound_device_count == 1 (NO device prefix!)
        st, bind_res, _ = self.api('POST', '/api/feishu/bind-code', {})
        self.assertEqual(st, 200)
        code_a = bind_res['code']
        _push_text_message(self.hub_conn, code_a, open_id='ou_alice01', event_id='ev_md_bind_a')
        wait_until(lambda: self.board.feishu_status().get('shared_bound') is True)
        wait_until(lambda: self.board.feishu_status().get('shared_device_count') == 1)

        sid = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid,
                'provider': 'antigravity',
                'native_session_id': sid,
                'title': 'tower-demo 多设备卡片验证',
                'model': 'gemini-4-neon-xhigh',
                'cwd': str(self.workspace),
                'project_name': 'tower-demo',
                'status': 'running',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
                'origin': 'app',
                'endpoint': 'antigravity_app',
            }
        self.board.feishu_service().scan_once()

        # Single-device completion card: NO device prefix, clean Project - Title - Model header!
        with self.board.lock:
            self.board.sessions[sid]['status'] = 'completed'
            self.board.sessions[sid]['turn_id'] = 'turn_single'
            self.board.sessions[sid]['last_activity_at'] = time.time() + 1
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 2)
        single_card = json.loads(self.platform.calls('POST', MSG_PATH)[1]['json']['content'])
        self.assertNotIn('subtitle', single_card['header'])
        self.assertEqual(
            single_card['header']['title']['content'],
            'tower-demo - 多设备卡片验证 - Gemini 4 Neon',
        )

        # 2. Bind a 2nd Mac ('Alice Mac Mini') to the SAME Feishu account (ou_alice01)!
        from tatai.integrations.feishu.relay_channel import RelayFeishuChannel
        mac2_identity = IdentityStore(self.data_b).load_or_create()
        mac2_ch = RelayFeishuChannel(
            relay_url=self.relay_url,
            identity=mac2_identity,
            agent_name='Alice Mac Mini',
            allow_insecure_loopback=True,
        )
        mac2_ch.start()
        self.addCleanup(mac2_ch.stop)
        wait_until(lambda: mac2_ch.state == 'connected')
        code_b = mac2_ch.request_bind_code(agent_name='Alice Mac Mini')['code']
        _push_text_message(self.hub_conn, code_b, open_id='ou_alice01', event_id='ev_md_bind_b')

        # Hub pushes bound_device_count == 2 to BOTH devices in real time!
        wait_until(lambda: mac2_ch.bound and mac2_ch.bound_device_count == 2)
        wait_until(lambda: self.board.feishu_status().get('shared_device_count') == 2)

        # Next completion card from Board A automatically includes device prefix: Device - Project - Title - Model!
        with self.board.lock:
            self.board.sessions[sid]['status'] = 'running'
        self.board.feishu_service().scan_once()
        with self.board.lock:
            self.board.sessions[sid]['status'] = 'completed'
            self.board.sessions[sid]['turn_id'] = 'turn_multi'
            self.board.sessions[sid]['last_activity_at'] = time.time() + 5
        self.board.feishu_service().scan_once()
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == 4)
        multi_card = json.loads(self.platform.calls('POST', MSG_PATH)[3]['json']['content'])
        self.assertEqual(
            multi_card['header']['title']['content'],
            'Alice MacBook - tower-demo - 多设备卡片验证 - Gemini 4 Neon',
        )

        # 3. Unbind 2nd Mac -> Board A immediately drops back to bound_device_count == 1!
        mac2_ch.unbind()
        wait_until(lambda: self.board.feishu_status().get('shared_device_count') == 1)

    def test_fixed_dashboard_entry_chat_tabs_and_bot_menu_multi_device(self):
        chat_id = 'oc_p2p_alice_001'
        tabs_store = [
            {'tab_id': 'tab_msg', 'tab_name': '消息', 'tab_type': 'message', 'tab_content': {}},
            {'tab_id': 'tab_user_doc', 'tab_name': '团队文档', 'tab_type': 'url', 'tab_content': {'url': 'https://docs.example.com/team'}},
        ]
        tab_seq = [0]

        def _list_tabs(rec):
            return 200, {'code': 0, 'msg': 'ok', 'data': {'chat_tabs': [dict(t) for t in tabs_store]}}

        def _create_tabs(rec):
            for t in (rec['json'] or {}).get('chat_tabs', []):
                tab_seq[0] += 1
                tabs_store.append({
                    'tab_id': f'tab_tower_{tab_seq[0]}',
                    'tab_name': t.get('tab_name', ''),
                    'tab_type': t.get('tab_type', 'url'),
                    'tab_content': dict(t.get('tab_content') or {}),
                })
            return 200, {'code': 0, 'msg': 'ok', 'data': {'chat_tabs': [dict(t) for t in tabs_store]}}

        def _update_tabs(rec):
            by_id = {t['tab_id']: t for t in tabs_store}
            for upd in (rec['json'] or {}).get('chat_tabs', []):
                cur = by_id.get(upd.get('tab_id'))
                if cur is not None:
                    cur['tab_name'] = upd.get('tab_name', cur['tab_name'])
                    cur['tab_content'] = dict(upd.get('tab_content') or cur['tab_content'])
            return 200, {'code': 0, 'msg': 'ok', 'data': {'chat_tabs': [dict(t) for t in tabs_store]}}

        def _delete_tabs(rec):
            drop = set((rec['json'] or {}).get('tab_ids', []))
            tabs_store[:] = [t for t in tabs_store if t.get('tab_id') not in drop]
            return 200, {'code': 0, 'msg': 'ok', 'data': {'chat_tabs': [dict(t) for t in tabs_store]}}

        base_tabs = f'/open-apis/im/v1/chats/{chat_id}/chat_tabs'
        self.platform.route('GET', f'{base_tabs}/list_tabs', _list_tabs)
        self.platform.route('POST', base_tabs, _create_tabs)
        self.platform.route('POST', f'{base_tabs}/update_tabs', _update_tabs)
        self.platform.route('DELETE', f'{base_tabs}/delete_tabs', _delete_tabs)

        # 1. Bind Board A ('Alice MacBook', slug='alice') via p2p message containing chat_id
        st, bind_res, _ = self.api('POST', '/api/feishu/bind-code', {})
        self.assertEqual(st, 200)
        code_a = bind_res['code']
        ev_bind_a = {
            'schema': '2.0',
            'header': {'event_id': 'ev_tab_bind_a', 'event_type': 'im.message.receive_v1', 'app_id': APP_ID},
            'event': {
                'sender': {'sender_type': 'user', 'sender_id': {'open_id': 'ou_alice01'}},
                'message': {
                    'message_id': 'om_in_tab_a',
                    'chat_id': chat_id,
                    'chat_type': 'p2p',
                    'message_type': 'text',
                    'content': json.dumps({'text': code_a}),
                },
            },
        }
        self.hub_conn.inbox.put(data_frame(json.dumps(ev_bind_a).encode('utf-8'), message_id='m_tab_a').encode())
        decode_reply(self.hub_conn.frames(timeout=4.0))

        # Single bound device -> 1 fixed tab named '看板首页' pointing to Alice's board home!
        expected_a_url = f'http://{self.relay_host}/tower/alice/'
        wait_until(lambda: any(
            t.get('tab_name') == '看板首页' and (t.get('tab_content') or {}).get('url') == expected_a_url
            for t in tabs_store
        ))
        # Non-Tower user tab is preserved untouched!
        self.assertTrue(any(t.get('tab_id') == 'tab_user_doc' for t in tabs_store))

        # 2. Bind 2nd device ('Mac Mini', url='.../tower/mini/') -> 2 fixed tabs (1 per device)!
        from tatai.integrations.feishu.relay_channel import RelayFeishuChannel
        mac2_identity = IdentityStore(self.data_b).load_or_create()
        expected_b_url = f'http://{self.relay_host}/tower/mini/'
        mac2_ch = RelayFeishuChannel(
            relay_url=self.relay_url,
            identity=mac2_identity,
            agent_name='Mac Mini',
            board_url=expected_b_url,
            allow_insecure_loopback=True,
        )
        mac2_ch.start()
        self.addCleanup(mac2_ch.stop)
        wait_until(lambda: mac2_ch.state == 'connected')
        code_b = mac2_ch.request_bind_code(agent_name='Mac Mini', board_url=expected_b_url)['code']
        _push_text_message(self.hub_conn, code_b, open_id='ou_alice01', event_id='ev_tab_bind_b')

        wait_until(lambda: [
            (t['tab_name'], (t.get('tab_content') or {}).get('url'))
            for t in tabs_store
            if t.get('tab_id') not in ('tab_msg', 'tab_user_doc')
        ] == [('Alice MacBook', expected_a_url), ('Mac Mini', expected_b_url)])
        self.assertTrue(any(t.get('tab_id') == 'tab_user_doc' for t in tabs_store))

        # 3. Clicking Feishu Bot Custom Menu (application.bot.menu_v6) sends a 2-button dashboard home card!
        before_msgs = len(self.platform.calls('POST', MSG_PATH))
        menu_ev = {
            'schema': '2.0',
            'header': {'event_id': 'ev_menu_1', 'event_type': 'application.bot.menu_v6', 'app_id': APP_ID},
            'event': {
                'operator': {'operator_id': {'open_id': 'ou_alice01'}},
                'event_key': 'tower_open_board',
            },
        }
        self.hub_conn.inbox.put(data_frame(json.dumps(menu_ev).encode('utf-8'), message_id='m_menu_1').encode())
        ack_code, _ = decode_reply(self.hub_conn.frames(timeout=4.0))
        self.assertEqual(ack_code, 200)
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == before_msgs + 1)
        menu_card_raw = self.platform.calls('POST', MSG_PATH)[-1]['json']['content']
        self.assertIn(expected_a_url, menu_card_raw)
        self.assertIn(expected_b_url, menu_card_raw)
        self.assertIn('打开 Alice MacBook', menu_card_raw)
        self.assertIn('打开 Mac Mini', menu_card_raw)

        # 4. Sending '看板' text command also replies with the multi-device home card!
        before_msgs = len(self.platform.calls('POST', MSG_PATH))
        _push_text_message(self.hub_conn, '看板', open_id='ou_alice01', event_id='ev_cmd_board')
        wait_until(lambda: len(self.platform.calls('POST', MSG_PATH)) == before_msgs + 1)
        cmd_card_raw = self.platform.calls('POST', MSG_PATH)[-1]['json']['content']
        self.assertIn(expected_a_url, cmd_card_raw)
        self.assertIn(expected_b_url, cmd_card_raw)

        # 5. Unbind 2nd device -> collapses back to 1 fixed tab ('看板首页')!
        mac2_ch.unbind()
        wait_until(lambda: [
            (t['tab_name'], (t.get('tab_content') or {}).get('url'))
            for t in tabs_store
            if t.get('tab_id') not in ('tab_msg', 'tab_user_doc')
        ] == [('看板首页', expected_a_url)])


if __name__ == '__main__':
    unittest.main()
