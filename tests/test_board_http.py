"""Run the standalone HTTP surface without opening a real host or sending messages."""
import base64
from contextlib import closing
import gzip
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import app_server_bridge
import server
from tatai.web import handler as web_handler
from tatai.web import auth as web_auth
from tatai.web import routes as web_routes
from tatai.web.handlers import antigravity as antigravity_handlers
from tatai.web.handlers import claude as claude_handlers
from tatai.web.handlers import codex as codex_handlers
from tatai.web.handlers import followups as followup_handlers
import session_hosts
from tatai.core import board as core_board
from tatai.core import prompts as core_prompts
from tatai.core import schedule_store
from tatai.core import team_orchestrator
from tatai.core import teams
from tatai.core.transcripts import read_raw_host_transcript
from tatai.core import uploads as core_uploads
from tatai.hosts.codex import turns as codex_turns
from tatai.remote.peer_hub import PeerStore
from tatai import paths, storage
import cli_turn_runner

SID='01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
NATIVE_SID='01a13323-1f19-7ec2-af68-1fe2ce0cd6ad'
WORKER_SID='01a13323-1f19-7ec2-af68-1fe2ce0cd6ac'
PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a7n8AAAAASUVORK5CYII=')


class BoardHTTPTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)
        values={'DATA_DIR':self.folder,'READ_MARKERS_FILE':self.folder/'read-markers.json',
            'FOLLOWUP_REQUESTS_FILE':self.folder/'followup-requests.json','CREATED_THREADS_FILE':self.folder/'created-threads.json',
            'UPLOADS_DIR':self.folder/'uploads','DRAFTS_DIR':self.folder/'uploads'/'.drafts'}
        for name,value in values.items():
            item=patch.object(paths,name,value);item.start();self.addCleanup(item.stop)
        for item in [patch.object(session_hosts,'DATA_DIR',self.folder),
                     patch.object(session_hosts,'DB',self.folder/'hosts.sqlite3'),
                     patch.object(session_hosts,'observed_sessions',return_value=[]),
                     patch.object(session_hosts,'owner',return_value={'provider':'codex'}),
                     patch.object(session_hosts,'status',return_value={}),
                     patch.object(core_board,'observation_boundary',return_value=1),
                     patch.object(web_routes,'relay_health',return_value={'connected':False}),
                     patch.object(web_routes,'relay_connected',return_value=False),
                     patch.object(web_routes,'read_enabled',return_value=False),
                     patch.object(followup_handlers,'read_enabled',return_value=False),
                     patch.object(claude_handlers,'read_enabled',return_value=False),
                     patch.object(antigravity_handlers,'read_enabled',return_value=False)]:
            item.start();self.addCleanup(item.stop)
        self.board=core_board.Board(('127.0.0.1',0),web_handler.Handler)
        self.port=self.board.server_address[1]
        item=patch.object(paths,'PORT',self.port);item.start();self.addCleanup(item.stop)
        self.board.sessions[SID]={'session_id':SID,'title':'测试会话','status':'completed','updated_at':1,
                                  'last_activity_at':1,'created_by_board':True,'app_unread':True}
        self.board.available_models=Mock(return_value=[{'id':'test-model','efforts':['high'],'default_effort':'high'}])
        self.board.available_usage_limits=Mock(return_value={'windows':[{'remainingPercent':50}]})
        self.board.questions=Mock()
        self.board.questions.get.return_value={'connected':True,'pending':[]}
        self.board.questions.answer.return_value={'ok':True}
        self.thread=threading.Thread(target=self.board.serve_forever,daemon=True);self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.board.shutdown();self.board.server_close();self.thread.join(timeout=2)

    def call(self,path,method='GET',payload=None,content_type='application/json',extra_headers=None):
        conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=3)
        data=json.dumps(payload).encode() if payload is not None and content_type=='application/json' else payload
        headers={'Origin':f'http://127.0.0.1:{self.port}'}
        headers.update(extra_headers or {})
        if data is not None:headers['Content-Type']=content_type
        conn.request(method,path,body=data,headers=headers)
        response=conn.getresponse();raw=response.read();conn.close()
        return response.status,raw

    def messages(self, sid=SID, query=''):
        status, payload = self.call(f'/api/sessions/{sid}/messages{query}')
        return status, json.loads(payload)

    def test_session_json_etag_revalidates_before_compression(self):
        def fetch(method='GET', **headers):
            with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)) as conn:
                conn.request(method, '/api/sessions', headers=headers)
                response = conn.getresponse()
                return response.status, dict(response.getheaders()), response.read()

        self.board.sessions[SID]['title'] = '会话' * 1024
        status, headers, plain = fetch()
        self.assertEqual(status, 200)
        tag = '"' + hashlib.sha256(plain).hexdigest()[:24] + '"'
        self.assertEqual(headers['ETag'], tag)
        status, headers, body = fetch(**{'Accept-Encoding': 'gzip'})
        self.assertEqual((status, headers['ETag'], headers['Content-Encoding']), (200, tag, 'gzip'))
        self.assertEqual(gzip.decompress(body), plain)
        for method in ('GET', 'HEAD'):
            with self.subTest(method=method):
                with patch.object(web_handler.gzip, 'compress', side_effect=AssertionError('304 ran gzip')):
                    status, headers, body = fetch(method, **{'If-None-Match': f'"other", W/{tag}', 'Accept-Encoding': 'gzip'})
                self.assertEqual((status, body), (304, b''))
                self.assertEqual(headers['ETag'], tag)
                self.assertEqual(headers['Cache-Control'], 'no-store')
                self.assertEqual(headers['Vary'], 'Accept-Encoding')
                self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                self.assertNotIn('Content-Encoding', headers)
        self.board.sessions[SID]['title'] = '已更新'
        status, headers, body = fetch(**{'If-None-Match': tag})
        self.assertEqual(status, 200)
        self.assertNotEqual(headers['ETag'], tag)
        self.assertEqual(json.loads(body)['sessions'][0]['title'], '已更新')

    def test_summary_badge_metrics_count_pending_and_attention_once(self):
        self.board.sessions.update({
            NATIVE_SID: {'session_id': NATIVE_SID, 'created_by_board': True, 'status': 'running'},
            WORKER_SID: {'session_id': WORKER_SID, 'created_by_board': True, 'status': 'running', 'needs_input': True},
            'waiting': {'session_id': 'waiting', 'created_by_board': True, 'status': 'completed', 'awaiting': 'other'},
            'archived': {'session_id': 'archived', 'created_by_board': True, 'status': 'completed', 'needs_input': True},
        })
        self.board.sessions[SID]['awaiting'] = 'question'
        self.board.archived_sessions['archived'] = 2
        status, raw = self.call('/api/summary')
        self.assertEqual(status, 200)
        doc = json.loads(raw)
        self.assertEqual(
            {k: doc[k] for k in ('total_count', 'running_count', 'unread_count', 'pending_count',
                                  'active_running_count', 'attention_count')},
            {'total_count': 4, 'running_count': 2, 'unread_count': 1, 'pending_count': 2,
             'active_running_count': 1, 'attention_count': 3},
        )

    def test_watch_reply_remains_running_after_mark_read(self):
        schedule_store.create_job({
            'name': '查询守望', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
            'schedule_kind': 'once', 'delay_seconds': 120,
            'target_config': {'session_id': SID, 'prompt': '拉取查询结果'},
        }, now=10)
        self.board.sessions[SID].update(prompt_at=20, last_activity_at=21)

        def assert_counts(unread):
            status, raw = self.call('/api/summary')
            self.assertEqual(status, 200)
            counts = json.loads(raw)
            self.assertEqual((counts['unread_count'], counts['active_running_count'], counts['running_count']),
                             (unread, 1, 0))
            self.assertEqual(counts['hosts']['codex']['running'], 0)
            status, raw = self.call('/api/sessions')
            self.assertEqual(status, 200)
            row = json.loads(raw)['sessions'][0]
            self.assertIs(row['unread'], bool(unread))
            self.assertEqual((row['status'], row['async_watches'][0]['status']), ('completed', 'active'))

        browser = web_auth.Principal(kind='browser', is_local=True, via='local')
        with patch.object(web_handler.Handler, '_resolve_current_principal', return_value=(browser, None)):
            assert_counts(1)
            self.assertEqual(self.call(f'/api/sessions/{SID}/read', 'POST', {})[0], 200)
            assert_counts(0)

    def test_teams_catalog_returns_only_the_current_default_presets_and_role_templates(self):
        status, body = self.call('/api/teams/catalog')
        self.assertEqual(status, 200, body)
        catalog = json.loads(body)
        self.assertEqual([preset['id'] for preset in catalog['presets']], ['tiered-dev', 'tiered-dev-claude', 'tiered-dev-company'])
        self.assertCountEqual([role['id'] for role in catalog['roles']], [
            'planner', 'plan-reviewer', 'coder', 'code-reviewer', 'verifier',
            'designer', 'qa', 'researcher', 'ops',
        ])

    def test_messages_single_session_keeps_default_and_browser_cursor(self):
        rollout = [
            {'role': 'user', 'text': '原问题'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '工具过程'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '单 Agent 结论'},
        ]
        with patch.object(web_routes, 'read_transcript', return_value={'messages': rollout, 'revision': 123}):
            status, default = self.messages()
            self.assertEqual(status, 200)
            self.assertEqual(default['messages'], rollout)
            self.assertNotIn('session_meta', default)
            self.assertNotIn('start', default)
            self.assertNotIn('pending_questions', default)
            _, unchanged = self.messages(query=f"?since=3&rev=123&stamp={default['stamp']}")
            self.assertTrue(unchanged['unchanged'])
            _, tail = self.messages(query='?final_only=1&tail=1&include_meta=1')
            self.assertEqual(tail['messages'], rollout[-1:])
            self.assertEqual((tail['start'], tail['total']), (1, 2))
            self.assertEqual(tail['session_meta'], {
                'session_id': SID, 'native_session_id': SID, 'title': '测试会话',
                'provider': 'codex', 'cwd': None, 'status': 'completed',
                'team_enabled': False, 'team_has_history': False, 'team_mode': 'single',
                'updated_at': 1, 'resolved_from': None,
            })

    def test_messages_final_only_retains_questions_and_current_process(self):
        rollout = [
            {'role': 'user', 'text': '第一轮'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '纯工具过程'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '请选择', 'tool_steps': [{'kind': 'question'}]},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '已确认'},
            {'role': 'user', 'text': '第二轮'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '在处理'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '当前工具调用'},
        ]
        self.board.sessions[SID]['status'] = 'running'
        pending = [{'id': 'q', 'questions': [{'question': '当前问题卡'}]}]
        self.board.questions.get.return_value = {'pending': pending}
        with patch.object(web_routes, 'read_transcript', return_value={'messages': rollout}):
            status, data = self.messages(query='?final_only=1')
        self.assertEqual(status, 200)
        self.assertEqual(data['messages'], rollout[:1] + rollout[2:])
        self.assertEqual(data['pending_questions'], pending)
        self.assertEqual((data['start'], data['total']), (0, 6))

    def test_messages_final_only_keeps_unphased_answers_and_hides_unphased_tool_noise(self):
        replies = [
            {'role': 'assistant', 'text': '旧记录的回答'},
            {'role': 'assistant', 'phase': None, 'text': '没有阶段的回答'},
            {'role': 'assistant', 'phase': '', 'images': [{'url': '/answer.png'}]},
        ]
        noise = {'role': 'assistant', 'phase': None, 'text': ' ', 'tool_steps': [{'kind': 'read'}]}
        with patch.object(web_routes, 'read_transcript', return_value={'messages': replies + [noise]}):
            status, data = self.messages(query='?final_only=1')
        self.assertEqual(status, 200)
        self.assertEqual(data['messages'], replies)

    def test_messages_team_and_single_to_team_return_baseline_and_conclusions(self):
        preset = teams.daily_dev_preset()
        for sid, converted in [(SID, True), (WORKER_SID, False)]:
            if converted:
                teams.enable_team_session(
                    sid, preset, data_dir=self.folder, bind_worker_sid=sid, bind_provider='codex',
                    baseline_messages=[{'role': 'user', 'text': '单 Agent 原问题'},
                                       {'role': 'assistant', 'text': '单 Agent 原回复'}],
                )
            else:
                self.board.sessions[sid] = {**self.board.sessions[SID], 'session_id': sid, 'is_team_root': True}
                teams.enable_team_session(sid, preset, data_dir=self.folder, virtual_root=True)
            for kind, body in [('user', '追问'), ('role_reply', '子角色结论'), ('handoff', '交接'),
                               ('checkpoint', '检查点'), ('user_confirmation', '用户作答'), ('gate', '终验')]:
                teams.append_ledger_entry(sid, kind, body, role_id='coder', data_dir=self.folder)
            status, data = self.messages(sid, '?final_only=1&include_meta=1')
            self.assertEqual(status, 200)
            baseline = ['单 Agent 原问题', '单 Agent 原回复'] if converted else []
            self.assertEqual([m['text'] for m in data['messages']],
                             baseline + ['追问', '子角色结论', '交接', '检查点', '用户作答', '终验'])
            self.assertEqual(data['session_meta']['team_mode'], 'single_to_multi' if converted else 'multi')
            self.assertTrue(data['session_meta']['team_enabled'])
            self.assertTrue(data['session_meta']['team_has_history'])

    def test_messages_question_card_echo_and_image_indices_follow_principal(self):
        rollout_path = self.folder / 'image-rollout.jsonl'
        rollout_path.write_text(json.dumps({
            'type': 'response_item', 'timestamp': '2026-12-05T15:46:50Z',
            'payload': {'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': '后续附图'},
                {'type': 'input_image', 'image_url': 'data:image/png;base64,' + base64.b64encode(PNG).decode()},
            ]},
        }) + '\n', encoding='utf-8')
        self.board.rollout_paths[WORKER_SID] = rollout_path
        attached, = read_raw_host_transcript(self.board, WORKER_SID)['messages']
        teams.enable_team_session(SID, teams.daily_dev_preset(), virtual_root=True)
        teams.append_ledger_entry(SID, 'user', '原问题')
        teams.record_user_question_confirmation(
            SID, {'q': '先给我解释'}, questions=[{'id': 'q', 'question': '怎么收口？'}], ticket_id='ticket',
        )
        teams.append_ledger_entry(SID, 'user', attached['text'], meta={
            'single_model_message': attached, 'native_session_id': WORKER_SID,
        })
        pending = [{'id': 'next', 'questions': [{'question': '下一张待答卡片'}]}]
        self.board.questions.get.return_value = {'pending': pending}

        status, data = self.messages()
        self.assertEqual(status, 200)
        self.assertNotIn('pending_questions', data)
        self.board.questions.get.assert_not_called()
        card = data['messages'][1]
        self.assertEqual(card['team_meta']['kind'], 'user_confirmation')
        self.assertEqual(card['team_meta']['qa_pairs'], [{'question': '怎么收口？', 'answer': '先给我解释'}])
        image_url = data['messages'][2]['images'][0]['url']
        self.assertEqual(image_url, f'/api/sessions/{SID}/images/2/0')
        self.assertEqual(self.call(image_url), (200, PNG))
        self.assertEqual(self.messages(query='?include_meta=1')[1]['pending_questions'], pending)

        guest = web_auth.Principal(kind='share_guest', is_local=False, via='remote', device_id=None,
                                   authenticated=True, share_session_id=SID, share_mode='view')
        with patch.object(web_handler.Handler, '_resolve_current_principal', return_value=(guest, None)):
            for query in ('', '?final_only=1&include_meta=1'):
                status, data = self.messages(query=query)
                self.assertEqual(status, 200)
                self.assertEqual([m['text'] for m in data['messages']], ['原问题', '后续附图'])
                self.assertNotIn('pending_questions', data)
                guest_url = data['messages'][1]['images'][0]['url']
                self.assertEqual(guest_url, f'/api/sessions/{SID}/images/1/0')
                self.assertEqual(self.call(guest_url), (200, PNG))
            self.assertEqual(self.call(image_url)[0], 404)

    def test_messages_unobserved_team_history_uses_readonly_ledger(self):
        preset = teams.daily_dev_preset()
        teams.enable_team_session(SID, preset, data_dir=self.folder, virtual_root=True)
        teams.append_ledger_entry(SID, 'gate', '已归档的终验', data_dir=self.folder)
        self.board.sessions.pop(SID)
        with patch('tatai.core.team_orchestrator.read_raw_host_transcript') as native, \
                patch('tatai.core.team_orchestrator.followup_outbox.reconcile') as reconcile:
            status, data = self.messages(query='?include_meta=1&tail=5')
        self.assertEqual(status, 200)
        self.assertEqual([m['text'] for m in data['messages']], ['已归档的终验'])
        self.assertEqual((data['start'], data['total']), (0, 1))
        self.assertTrue(data['stamp'].startswith('team:'))
        self.assertEqual((data['followup'], data['queued_messages'], data['outbox']), (None, [], []))
        native.assert_not_called()
        reconcile.assert_not_called()
        self.assertNotIn(SID, self.board.sessions)

        # Older releases could delete the team state and keep the ledger.
        with closing(teams._open_db(self.folder, write=True)) as conn, conn:
            conn.execute('DELETE FROM team_sessions WHERE root_session_id=?', (SID,))
        status, legacy = self.messages()
        self.assertEqual(status, 200)
        self.assertEqual(legacy['messages'][0]['text'], '已归档的终验')

    def test_messages_explicit_alias_is_unique_and_ignores_hidden_worker(self):
        self.board.sessions[SID]['native_session_id'] = NATIVE_SID
        self.board.sessions[WORKER_SID] = {**self.board.sessions[SID], 'session_id': WORKER_SID}
        preset = teams.daily_dev_preset()
        teams.enable_team_session(SID, preset, data_dir=self.folder)
        teams.bind_worker_session(SID, 'coder', WORKER_SID, 'codex', NATIVE_SID, data_dir=self.folder)
        self.assertEqual(self.messages(NATIVE_SID), (404, {'error': 'task not observed'}))
        status, data = self.messages(NATIVE_SID, '?resolve_alias=1&include_meta=1')
        self.assertEqual(status, 200)
        self.assertEqual(data['session_meta']['session_id'], SID)
        self.assertEqual(data['session_meta']['resolved_from'], NATIVE_SID)
        duplicate = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ab'
        self.board.sessions[duplicate] = {**self.board.sessions[SID], 'session_id': duplicate}
        self.assertEqual(self.messages(NATIVE_SID, '?resolve_alias=1')[0], 404)
        self.assertEqual(self.messages(SID, '?resolve_alias=1&include_meta=1')[1]['session_meta']['resolved_from'], None)

    def test_messages_rejects_invalid_tail_and_reports_unknown_ids(self):
        self.assertEqual(self.messages(NATIVE_SID, '?resolve_alias=1')[0], 404)
        for value in ('', '0', '-1', 'abc', '1&tail=2'):
            with self.subTest(value=value):
                self.assertEqual(self.messages(query=f'?tail={value}')[0], 400)

    def test_messages_guest_cannot_resolve_alias_or_read_private_metadata(self):
        guest = web_auth.Principal(kind='share_guest', is_local=False, via='remote', device_id=None,
                                   authenticated=True, share_session_id=SID, share_mode='view')
        self.board.sessions[SID]['cwd'] = '/fixture/private'
        other = {**self.board.sessions[SID], 'session_id': WORKER_SID, 'native_session_id': SID}
        self.board.sessions[WORKER_SID] = other
        with patch.object(web_handler.Handler, '_resolve_current_principal', return_value=(guest, None)):
            status, data = self.messages(query='?include_meta=1&resolve_alias=1')
            self.assertEqual(status, 200)
            self.assertNotIn('session_meta', data)
            self.board.sessions.pop(SID)
            self.assertEqual(self.messages(query='?resolve_alias=1')[0], 404)

    def test_messages_plugin_readers_use_the_board_api_and_canonical_id(self):
        (self.folder / 'token').write_text(self.board.token, encoding='utf-8')
        interpreter = self.folder / 'runtime' / 'interpreter'
        interpreter.parent.mkdir(exist_ok=True)
        interpreter.write_text(sys.executable + '\n', encoding='utf-8')
        preset = teams.daily_dev_preset()
        self.board.sessions[SID]['native_session_id'] = NATIVE_SID
        teams.enable_team_session(SID, preset, data_dir=self.folder,
                                  baseline_messages=[{'role': 'user', 'text': '切换前的问题'}])
        teams.append_ledger_entry(SID, 'gate', '切换后的终验', data_dir=self.folder)
        plugins = Path(__file__).resolve().parents[1] / 'plugins'
        for name in ('session-board', 'session-board-antigravity', 'session-board-claude'):
            with self.subTest(plugin=name):
                scripts = plugins / name / 'scripts'
                result = subprocess.run(
                    ['/bin/sh', str(scripts / 'run-python.sh'), '-B', str(scripts / 'read_session.py'),
                     SID, '--no-alias', '--format', 'json', '--all'],
                    env={**os.environ, 'BOARD_DATA_DIR': str(self.folder), 'BOARD_PORT': str(self.port)},
                    text=True, capture_output=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn('ResourceWarning', result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(data['source'], 'http')
                self.assertEqual(data['session_meta']['session_id'], SID)
                self.assertEqual([m['text'] for m in data['messages']], ['切换前的问题', '切换后的终验'])

    def test_known_computers_merge_filter_and_persist_without_replacing_order(self):
        cookie = self.board.auth.session_cookie_header().split(';', 1)[0]
        headers = {'Cookie': cookie}
        secrets = {
            'device_id': 'private-device-id', 'device_private_pkcs8': 'private-key',
            'device_public': 'device-key', 'agent_public': 'agent-key', 'access_pin': '431285',
        }
        local_peer = {'agent_id': 'mini', 'slug': 'jingang', 'alias': 'mac_mini', **secrets}
        PeerStore(self.folder).save([local_peer])
        initial = {'computer_order': ['mini'], 'computer_order_updated_at': 123}
        self.assertEqual(self.call('/api/ui-preferences', 'POST', initial, extra_headers=headers)[0], 200)

        incoming = [
            {'agent_id': 'mini', 'slug': 'old-slug', 'alias': '旧备注', **secrets},
            {'agent_id': 'other', 'slug': 'other-mac', 'agent_name': '另一台电脑',
             'relay_url': 'wss://jofun.net/tower/', 'paired_at': 125, **secrets},
            {'agent_id': 'bad-url', 'slug': 'bad-url', 'relay_url': 'https://name:pin@example.com/tower'},
            {'agent_id': ['bad-id'], 'slug': 'bad-id'},
            {'agent_id': 'bad-slug', 'slug': 'wrong/slash'},
        ]
        remote_headers = {
            web_auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.REMOTE_PRINCIPAL_VALUE,
            web_auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43,
        }
        post = {'known_computers': incoming + [
            {'agent_id': f'peer-{index}', 'slug': f'mac-{index}'} for index in range(26)
        ]}
        status, body = self.call('/api/ui-preferences', 'POST', post, extra_headers=remote_headers)
        self.assertEqual(status, 200, body)
        prefs = json.loads(body)
        self.assertEqual(prefs['computer_order'], ['mini'])
        self.assertEqual(prefs['computer_order_updated_at'], 123)
        known = prefs['known_computers']
        self.assertEqual(len(known), 24)
        self.assertEqual(known[:2], [
            {'agent_id': 'mini', 'slug': 'jingang', 'alias': 'mac_mini'},
            {'agent_id': 'other', 'slug': 'other-mac', 'agent_name': '另一台电脑',
             'relay_url': 'https://jofun.net/tower', 'paired_at': 125},
        ])
        self.assertTrue(all(not record.keys() & secrets.keys() for record in known))
        self.assertFalse(any(record['agent_id'].startswith('bad-') for record in known))
        stored = (self.folder / 'ui-preferences.json').read_text(encoding='utf-8')
        self.assertFalse(any(field in stored for field in secrets))
        self.board.ui_preferences = None
        for path in ('/api/ui-preferences', '/api/sessions'):
            status, body = self.call(path, extra_headers=remote_headers)
            self.assertEqual(status, 200, body)
            data = json.loads(body)
            self.assertEqual(data.get('ui_preferences', data)['known_computers'], known)
            legacy_data = json.loads(self.call(path)[1])
            self.assertNotIn('known_computers', legacy_data.get('ui_preferences', legacy_data))
        self.assertEqual(self.call('/api/ui-preferences', 'POST', post)[0], 403)
        self.assertEqual(self.call('/api/ui-preferences', 'POST', {'known_computers': {}}, extra_headers=headers)[0], 400)
        status, body = self.call('/api/ui-preferences', 'POST', {'computer_order': ['other']}, extra_headers=headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)['known_computers'], known)

    def test_quick_links_crud_persistence_and_visibility(self):
        api = '/api/ui-preferences'
        owner = {'Cookie': self.board.auth.session_cookie_header().split(';', 1)[0]}
        remote = {
            web_auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.REMOTE_PRINCIPAL_VALUE,
            web_auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43,
        }
        path = self.folder / 'ui-preferences.json'
        old = {
            'computer_order': ['peer'], 'computer_order_updated_at': 123,
            'known_computers': [{'agent_id': 'peer', 'slug': 'test-peer'}],
        }
        path.write_text(json.dumps(old), encoding='utf-8')
        initial = json.loads(self.call(api, extra_headers=owner)[1])
        self.assertEqual(initial, {**old, 'quick_links': [], 'quick_links_updated_at': 0,
                                   'last_team_preset_id': '', 'last_team_preset_updated_at': 0})

        event_seq = self.board.event_seq
        links = [{'label': '  Example  docs ', 'url': 'https://example.com/docs'},
                 {'id': 'home', 'label': 'Home', 'url': 'http://example.com/'}]
        status, raw = self.call(api, 'POST', {'quick_links': links}, extra_headers=remote)
        self.assertEqual(status, 200, raw)
        saved = json.loads(raw)
        docs, home = saved['quick_links']
        self.assertRegex(docs['id'], r'^ql_[a-f0-9]{12}$')
        self.assertEqual(docs['label'], 'Example docs')
        self.assertEqual(home, links[1])
        self.assertTrue(saved['updated'])
        self.assertGreater(saved['quick_links_updated_at'], 0)
        self.assertEqual(self.board.event_seq, event_seq + 1)
        again = json.loads(self.call(api, 'POST', {'quick_links': links}, extra_headers=remote)[1])
        self.assertFalse(again['updated'])
        self.assertEqual(self.board.event_seq, event_seq + 1)

        self.board.ui_preferences = None
        for endpoint in (api, '/api/sessions', '/api/summary'):
            with self.subTest(endpoint=endpoint):
                status, raw = self.call(endpoint, extra_headers=owner)
                self.assertEqual(status, 200, raw)
                payload = json.loads(raw)
                prefs = payload.get('ui_preferences', payload)
                self.assertEqual(prefs['quick_links'], saved['quick_links'])
                self.assertEqual(prefs['quick_links_updated_at'], saved['quick_links_updated_at'])
                anonymous = json.loads(self.call(endpoint)[1])
                self.assertNotIn('quick_links', anonymous.get('ui_preferences', anonymous))

        guest = {web_auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
                 web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.SHARE_GUEST_PRINCIPAL_VALUE,
                 web_auth.HEADER_SHARE_ID: self.board.share_store().create(
                     SID, mode='chat', tool_policy='readonly').share_id_str}
        for endpoint in (api, '/api/sessions', '/api/summary'):
            status, raw = self.call(endpoint, extra_headers=guest)
            self.assertEqual(status, 403, raw)
            self.assertNotIn(b'example.com', raw)
        self.assertEqual(self.call(api, 'POST', {'quick_links': []}, extra_headers=guest)[0], 403)
        self.assertEqual(self.call(api, 'POST', {'quick_links': []})[0], 403)
        self.assertEqual(self.board.event_seq, event_seq + 1)

        reordered = [home, {**docs, 'label': 'Updated'}]
        edited = json.loads(self.call(api, 'POST', {'quick_links': reordered}, extra_headers=owner)[1])
        self.assertEqual(edited['quick_links'], reordered)
        self.assertGreater(edited['quick_links_updated_at'], saved['quick_links_updated_at'])
        status, raw = self.call(api, 'POST', {'quick_links': []}, extra_headers=owner)
        self.assertEqual(status, 200, raw)
        deleted = json.loads(raw)
        self.assertEqual(deleted['quick_links'], [])
        self.assertGreater(deleted['quick_links_updated_at'], edited['quick_links_updated_at'])
        self.assertEqual(self.board.event_seq, event_seq + 3)
        self.assertEqual(json.loads(path.read_text()), {
            **old, 'quick_links': [], 'quick_links_updated_at': deleted['quick_links_updated_at'],
            'last_team_preset_id': '', 'last_team_preset_updated_at': 0,
        })

    def test_quick_links_validation_and_full_list_at_url_limit(self):
        headers = {'Cookie': self.board.auth.session_cookie_header().split(';', 1)[0]}
        api = '/api/ui-preferences'
        good = {'label': 'Example', 'url': 'https://example.com/'}
        invalid_urls = ['javascript:alert(1)', 'data:text/plain,test', 'file:///tmp/example',
                        '/relative', '//example.com', 'https:///missing-host', 'http://',
                        'https://[invalid', 'https://example.com/\nfoo', 'https://example.com/\x7f',
                        'https://example.com/\xa0', 'https://example.com/a b', good['url'] + 'x' * 2048]
        invalid = [None, {}, [None], [good] * 13, [{'url': good['url']}],
                   [{**good, 'label': ' ' * 3}], [{**good, 'label': 'a' * 33}],
                   [{**good, 'label': 2}], [{**good, 'url': 2}], [{**good, 'extra': 'x'}],
                   [{**good, 'id': None}], [{**good, 'id': 'with.dot'}],
                   [{**good, 'id': 'same'}] * 2]
        invalid.extend([{**good, 'url': url}] for url in invalid_urls)
        event_seq = self.board.event_seq
        for links in invalid:
            with self.subTest(links=str(links)[:90]):
                status, body = self.call(api, 'POST', {'quick_links': links}, extra_headers=headers)
                self.assertEqual(status, 400, body)
        self.assertEqual(self.board.event_seq, event_seq)
        long_url = good['url'] + '😀' * (2048 - len(good['url']))
        full = [{'label': f'Example {i}', 'url': long_url} for i in range(12)]
        status, raw = self.call(api, 'POST', {'quick_links': full}, extra_headers=headers)
        self.assertEqual(status, 200, raw[:200])
        self.assertEqual(len(json.loads(raw)['quick_links']), 12)
        self.board.ui_preferences = None
        self.assertEqual(len(json.loads(self.call(api, extra_headers=headers)[1])['quick_links']), 12)

    def test_read_surfaces_and_removed_business_routes(self):
        for path in ['/','/assets/vendor/marked.umd.js','/health','/api/sessions','/api/models',
                     '/api/usage-limits',f'/api/sessions/{SID}/questions']:
            status,body=self.call(path);self.assertEqual(status,200,path)
        status,body=self.call('/health');self.assertEqual(json.loads(body)['service'],'session-board')
        status,body=self.call('/api/sessions');self.assertEqual(json.loads(body)['sessions'][0]['title'],'测试会话')
        for path in ['/internal/topic-context','/api/workflow-transfer',f'/api/sessions/{SID}/delivery']:
            self.assertEqual(self.call(path,'POST',{})[0],404,path)

    def test_session_list_question_payload_matches_detail_for_each_source(self):
        headers = {'Cookie': self.board.auth.session_cookie_header().split(';', 1)[0]}
        task = self.board.sessions[SID]
        task.update(status='running')
        self.board.sessions[WORKER_SID] = dict(task, session_id=WORKER_SID, provider='antigravity', status='completed')
        question = {'id': 'q0', 'question': '如何继续？', 'options': [{'label': '继续', 'description': '使用当前方案'}]}
        cases = (
            ('claude', 'wait'), ('antigravity', 'wait'), ('antigravity', 'desktop'),
            ('codex', 'bridge'), ('codex', 'native'),
        )
        for provider, source in cases:
            with self.subTest(source=source, provider=provider):
                task.update(provider=provider, needs_input=source == 'native')
                ticket = None
                waits = None
                desktop_path = self.folder / 'transcript.jsonl'
                if source == 'wait':
                    waits = (web_routes.claude_waits if provider == 'claude' else web_routes.antigravity_waits)(self.board)
                    ticket = waits.open(SID, 'question', 60, {'questions': [question]})
                elif source == 'desktop':
                    desktop_path.write_text(json.dumps({
                        'type': 'PLANNER_RESPONSE', 'step_index': 7,
                        'tool_calls': [{'name': 'ask_question', 'args': {'questions': json.dumps([question])}}],
                    }) + '\n', encoding='utf-8')
                    self.board.antigravity_transcripts[SID] = desktop_path
                    self.board.antigravity_transcripts[WORKER_SID] = desktop_path
                else:
                    group = {'id': source, 'kind': 'blocking', 'turn_id': 'turn', 'questions': [question]}
                    bridge = Mock(spec=app_server_bridge.AppServerBridge)
                    bridge.pending_questions.return_value = [group] if source == 'bridge' else []
                    self.board.followups[SID] = {'bridge': bridge}
                    if source == 'native':
                        def read_native(sid):
                            self.assertEqual(sid, SID)
                            self.assertFalse(self.board.lock._is_owned())
                            return {'connected': False, 'pending': [group], 'error': '状态暂不可用'}

                        self.board.questions.get.side_effect = read_native

                with patch.object(web_routes.antigravity_launch, 'resolve_agy', return_value='/fixture/agy'):
                    status, body = self.call('/api/sessions', extra_headers=headers)
                    self.assertEqual(status, 200, body)
                    rows = {row['session_id']: row for row in json.loads(body)['sessions']}
                    row = rows[SID]
                    self.assertEqual(row['awaiting'], 'question')
                    self.assertTrue(row['needs_input'])
                    self.assertNotIn('pending_questions', rows[WORKER_SID])
                    self.assertNotIn('questions_connected', rows[WORKER_SID])
                    status, body = self.call(f'/api/sessions/{SID}/questions', extra_headers=headers)
                    self.assertEqual(status, 200, body)
                    data = json.loads(body)
                self.assertEqual(row['pending_questions'], data['pending'])
                self.assertIs(row['questions_connected'], data['connected'])
                self.assertEqual(row['awaiting_ticket'], data['pending'][0]['id'])
                self.assertEqual(data['pending'][0]['questions'][0]['question'], question['question'])
                if ticket:
                    self.assertEqual(row['awaiting_deadline'], ticket['deadline'])
                    waits.close(ticket['id'])
                if source == 'desktop':
                    self.assertTrue(row['desktop_awaiting_question'])
                    self.assertEqual(row['awaiting_ticket'], 'desktop-7')
                    self.assertTrue(data['pending'][0]['desktop_only'])
                    self.assertTrue(data['pending'][0]['can_continue_from_board'])
                if source == 'native':
                    self.assertEqual(self.board.questions.get.call_count, 2)
                else:
                    self.board.questions.get.assert_not_called()

        self.assertNotIn('pending_questions', task)
        self.assertNotIn('questions_connected', task)

    def test_share_guest_metadata_excludes_session_list_question_payload(self):
        self.board.sessions[SID]['provider'] = 'claude'
        web_routes.claude_waits(self.board).open(SID, 'question', 60, {'questions': [{'question': '待回答'}]})
        share = self.board.share_store().create(SID, mode='view')
        headers = {
            web_auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            web_auth.HEADER_REMOTE_PRINCIPAL: web_auth.SHARE_GUEST_PRINCIPAL_VALUE,
            web_auth.HEADER_SHARE_ID: share.share_id_str,
        }
        self.assertEqual(self.call('/api/sessions', extra_headers=headers)[0], 403)
        status, body = self.call('/api/share/session', extra_headers=headers)
        self.assertEqual(status, 200, body)
        row = json.loads(body)['session']
        self.assertEqual(row['awaiting'], 'question')
        self.assertNotIn('pending_questions', row)
        self.assertNotIn('questions_connected', row)

    def test_sessions_project_worker_activity_only_while_team_is_running(self):
        worker_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6af'
        other_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6b0'
        preset = teams.daily_dev_preset()
        teams.enable_team_session(SID, preset, data_dir=self.folder)
        teams.bind_worker_session(SID, 'coder', worker_sid, 'codex', worker_sid, data_dir=self.folder)
        teams.update_team_state(SID, status='running', active_worker_sid=worker_sid, data_dir=self.folder)
        with self.board.lock:
            self.board.sessions[SID].update(status='running', last_activity_at=10, updated_at=20,
                                            subagent_activity_at=5)
            self.board.sessions[worker_sid] = {
                'session_id': worker_sid, 'last_activity_at': 40, 'updated_at': 60,
                'subagent_activity_at': 70, 'active_subagents': [{'id': 'bg:task-1', 'updated_at': 90}],
            }
            self.board.sessions[other_sid] = {
                'session_id': other_sid, 'title': '较新的历史会话', 'status': 'completed',
                'created_by_board': True, 'last_activity_at': 30, 'updated_at': 30,
            }
            self.board.followups[worker_sid] = {'status': 'running', 'updated_at': 100}
            self.board.read_markers[SID] = 15

        def listed():
            status, body = self.call('/api/sessions')
            self.assertEqual(status, 200, body)
            return {row['session_id']: row for row in json.loads(body)['sessions']}

        row = listed()[SID]
        self.assertEqual((row['last_activity_at'], row['updated_at'], row['subagent_activity_at']), (100, 100, 70))
        self.assertEqual(row['active_subagents'], [{'id': 'bg:task-1', 'updated_at': 90}])
        self.assertFalse(row['unread'])
        with self.board.lock:
            self.board.followups[worker_sid].update(status='completed', updated_at=200)
        row = listed()[SID]
        self.assertEqual((row['last_activity_at'], row['updated_at']), (90, 90))

        teams.update_team_state(SID, status='idle', data_dir=self.folder)
        with self.board.lock:
            self.board.sessions[SID]['status'] = 'completed'
            self.board.followups[worker_sid].update(status='running')
        sessions = listed()
        self.assertEqual(list(sessions), [other_sid, SID])
        row = sessions[SID]
        self.assertEqual((row['last_activity_at'], row['updated_at'], row['subagent_activity_at']), (10, 20, 5))
        self.assertFalse(row['unread'])

    def test_quota_usage_defaults_filters_and_validation(self):
        status, body = self.call('/api/quota-usage')
        report = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(report['ok'])
        self.assertEqual((report['host'], report['windowHours'], report['model']), ('codex', 168, 'all'))
        self.assertEqual([host['id'] for host in report['hosts']], ['codex', 'claude', 'antigravity'])
        self.assertEqual(report['projects'], [])
        status, body = self.call('/api/quota-usage?host=claude&window=5h&model=Gemini+%28Preview%29&refresh=1')
        self.assertEqual(status, 200)
        report = json.loads(body)
        self.assertEqual((report['host'], report['windowHours'], report['model']), ('claude', 5, 'Gemini (Preview)'))
        status, body = self.call('/api/quota-usage?host=codex&window=24h&model=gemini-4-neon&refresh=0')
        self.assertEqual(status, 200)
        report = json.loads(body)
        self.assertEqual((report['host'], report['windowHours'], report['model']), ('codex', 24, 'gemini-4-neon'))
        for query in ('host=trae', 'window=3h', 'model=', 'model=%0A', 'model=%FF', 'model=%XX',
                      'refresh=2', 'refresh=1&refresh=0', 'unknown=1'):
            self.assertEqual(self.call('/api/quota-usage?' + query)[0], 400, query)

    def test_aiden_usage_limits_unconfigured_live_refresh_fallback_and_offline(self):
        # 1. Unconfigured aiden_gw -> installed=False, empty windows
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=None):
            status, body = self.call('/api/aiden-usage-limits')
            data = json.loads(body)
            self.assertEqual(status, 200)
            self.assertFalse(data['installed'])
            self.assertEqual(data['windows'], [])

        # 2. Live fake Aiden local gateway: /v2/quota primary + ?refresh=1 + /v1/models fallback
        seen_paths = []
        state = {'quota_ok': True, 'pct': 95.86}

        class FakeAiden(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                seen_paths.append(self.path)
                if self.path.startswith('/v2/quota'):
                    if not state['quota_ok']:
                        self.send_response(500); self.end_headers(); return
                    if 'refresh=true' in self.path:
                        state['pct'] = 94.25
                    payload = {'object': 'gateway_quota_state', 'data': [{
                        'model': 'gemini-4-neon',
                        'quota_available_percent': state['pct'],
                        'quota_window_hours': 24,
                        'window_start_time_ms': 1796093922289,
                        'quota_reset_time_ms': 1796180322289,
                        'quota_release_mode': 'fixed_window',
                    }]}
                elif self.path.startswith('/v1/models'):
                    payload = {'object': 'list', 'data': [{
                        'id': 'gemini-4-neon',
                        'quota_available_percent': 88.5,
                        'quota_window_hours': 24,
                        'quota_reset_time_ms': 1796180322289,
                    }]}
                else:
                    self.send_response(404); self.end_headers(); return
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        gw = ThreadingHTTPServer(('127.0.0.1', 0), FakeAiden)
        gw_thread = threading.Thread(target=gw.serve_forever, daemon=True)
        gw_thread.start()
        self.addCleanup(lambda: (gw.shutdown(), gw.server_close(), gw_thread.join(timeout=2)))
        base_url = f'http://127.0.0.1:{gw.server_address[1]}/v1'

        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=base_url):
            self.board.aiden_usage_limits = None
            self.board.aiden_usage_updated_at = 0
            status, body = self.call('/api/aiden-usage-limits')
            data = json.loads(body)
            self.assertEqual(status, 200)
            self.assertTrue(data['installed'])
            self.assertFalse(data.get('gatewayOffline'))
            self.assertEqual(len(data['windows']), 1)
            win = data['windows'][0]
            self.assertEqual(win['windowDurationMins'], 1440)
            self.assertEqual(win['windowLabel'], '24 小时')
            self.assertEqual(win['shortWindowLabel'], '24h')
            self.assertAlmostEqual(win['remainingPercent'], 95.86)
            self.assertAlmostEqual(win['resetsAt'], 1796180322.289, places=2)
            self.assertAlmostEqual(win['windowStartAt'], 1796093922.289, places=2)
            self.assertEqual(len(seen_paths), 1)

            # Cached hit avoids repeated gateway call
            status2, body2 = self.call('/api/aiden-usage-limits')
            self.assertEqual(status2, 200)
            self.assertEqual(len(seen_paths), 1)

            # Forced refresh bypasses cache and forwards refresh=true
            status3, body3 = self.call('/api/aiden-usage-limits?refresh=1')
            data3 = json.loads(body3)
            self.assertEqual(status3, 200)
            self.assertAlmostEqual(data3['windows'][0]['remainingPercent'], 94.25)
            self.assertIn('/v2/quota?model=gemini-4-neon&refresh=true', seen_paths)

            # Fallback to /v1/models when /v2/quota errors
            state['quota_ok'] = False
            status4, body4 = self.call('/api/aiden-usage-limits?refresh=1')
            data4 = json.loads(body4)
            self.assertEqual(status4, 200)
            self.assertAlmostEqual(data4['windows'][0]['remainingPercent'], 88.5)

        # 3. Closed loopback port without force -> reports gatewayOffline without spawning
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        dead_port = sock.getsockname()[1]
        sock.close()
        with patch.object(app_server_bridge, '_read_aiden_gw_config', return_value=f'http://127.0.0.1:{dead_port}/v1'), \
             patch.object(app_server_bridge, '_ensure_aiden_gateway_running') as ensure_mock:
            self.board.aiden_usage_limits = None
            self.board.aiden_usage_updated_at = 0
            status5, body5 = self.call('/api/aiden-usage-limits')
            data5 = json.loads(body5)
            self.assertEqual(status5, 200)
            self.assertTrue(data5['installed'])
            self.assertTrue(data5['gatewayOffline'])
            self.assertEqual(data5['windows'], [])
            ensure_mock.assert_not_called()

    def test_runtime_health_does_not_probe_external_host_connections(self):
        with patch.object(web_routes,'relay_health',return_value={}) as relay, patch.object(session_hosts,'status',return_value={}) as hosts:
            status,body=self.call('/health?scope=runtime')
            self.assertEqual(status,200)
            value=json.loads(body)
            self.assertEqual(set(value),{'service','pid','runtime','booted_at','observed_since'})
            self.assertEqual(value['service'],'session-board')
            relay.assert_not_called();hosts.assert_not_called()
            self.call('/health')
            relay.assert_called_once();hosts.assert_called_once()

    def test_image_followup_questions_read_markers_and_new_task(self):
        status,body=self.call(f'/api/sessions/{SID}/uploads','POST',PNG,'image/png')
        self.assertEqual(status,201);image_id=json.loads(body)['image_id']
        self.assertEqual(self.call(f'/api/sessions/{SID}/uploads/{image_id}'),(200,PNG))
        with patch.object(codex_turns,'AppServerBridge') as bridge:
            status,body=self.call(f'/api/sessions/{SID}/followup','POST',
                {'prompt':'查看图片','image_ids':[image_id],'client_request_id':'http-photo-request'})
            self.assertEqual(status,202);bridge.return_value.start.assert_called_once()
        self.assertTrue((self.folder/'board-state.sqlite3').is_file())
        self.assertIn(f'{SID}:http-photo-request',storage.load_followup_requests(self.folder))
        self.assertEqual(self.call(f'/api/sessions/{SID}/questions','POST',{'answers':{}})[0],200)
        self.assertEqual(self.call(f'/api/sessions/{SID}/read','POST',{})[0],200)
        self.assertIn(SID,storage.load_read_markers(self.folder))
        result={'project':{'name':'项目','roots':[{'path':str(self.folder)}]}}
        with patch.object(codex_handlers,'query_app_server',side_effect=[[result]]),patch.object(codex_handlers,'AppServerBridge') as bridge:
            bridge.return_value.start_error=None;bridge.return_value.task_id='01a13323-1f19-7ec2-af68-1fe2ce0cd6af'
            status,body=self.call('/api/threads','POST',{'projectId':SID,'prompt':'新任务'})
            self.assertEqual(status,201);bridge.return_value.start.assert_called_once()
            # the same process creates the thread and only then sends the first message
            self.assertEqual(bridge.call_args.kwargs['start_params'],{'projectId':SID,'cwd':str(self.folder)})
            bridge.return_value.proceed.set.assert_called_once()
            self.assertEqual(bridge.return_value.prompt, core_prompts.with_reply_style(
                core_prompts.with_visual_guidance('新任务', host='codex'),
            ))
        self.assertEqual(json.loads(body)['threadId'],'01a13323-1f19-7ec2-af68-1fe2ce0cd6af')

    def test_eight_image_limit_for_drafts_followups_and_presented_prompt(self):
        # 1) New-session draft accepts up to 8 images, rejects 9, and allows 16 draft uploads before 413
        draft_id='11111111-2222-4333-8444-555555555555'
        draft_ids=[]
        for _ in range(8):
            st,raw=self.call(f'/api/drafts/{draft_id}/uploads','POST',PNG,'image/png')
            self.assertEqual(st,201,raw)
            draft_ids.append(json.loads(raw)['image_id'])
        self.assertEqual(len(core_uploads.draft_images(draft_id,draft_ids)),8)
        result={'project':{'name':'项目','roots':[{'path':str(self.folder)}]}}
        with patch.object(codex_handlers,'query_app_server',side_effect=[[result]]),patch.object(codex_handlers,'AppServerBridge') as bridge:
            bridge.return_value.start_error=None;bridge.return_value.task_id='01a13323-1f19-7ec2-af68-1fe2ce0cd6b0'
            st,raw=self.call('/api/threads','POST',{'projectId':SID,'prompt':'八图新任务','draftId':draft_id,'image_ids':draft_ids})
            self.assertEqual(st,201,raw)
            adopted_dir=self.folder/'uploads'/'01a13323-1f19-7ec2-af68-1fe2ce0cd6b0'
            self.assertEqual(len(list(adopted_dir.iterdir())),8)

        draft_id2='22222222-3333-4444-8555-666666666666'
        draft_ids2=[]
        for _ in range(16):
            st,raw=self.call(f'/api/drafts/{draft_id2}/uploads','POST',PNG,'image/png')
            self.assertEqual(st,201,raw)
            draft_ids2.append(json.loads(raw)['image_id'])
        with self.assertRaises(ValueError):
            core_uploads.draft_images(draft_id2,draft_ids2[:9])
        with patch.object(codex_handlers,'query_app_server',side_effect=[[result]]),patch.object(codex_handlers,'AppServerBridge'):
            st,raw=self.call('/api/threads','POST',{'projectId':SID,'prompt':'九图拒收','draftId':draft_id2,'image_ids':draft_ids2[:9]})
            self.assertEqual(st,400,raw)
        st,raw=self.call(f'/api/drafts/{draft_id2}/uploads','POST',PNG,'image/png')
        self.assertEqual(st,413,raw)
        self.assertEqual(json.loads(raw)['error'],'一次最多附 8 张图片')

        # 2) Codex followup accepts 8 images and rejects 9; presented_prompt restores all 8
        sess_ids=[]
        for _ in range(9):
            st,raw=self.call(f'/api/sessions/{SID}/uploads','POST',PNG,'image/png')
            self.assertEqual(st,201,raw)
            sess_ids.append(json.loads(raw)['image_id'])
        with patch.object(codex_turns,'AppServerBridge') as bridge:
            st,raw=self.call(f'/api/sessions/{SID}/followup','POST',
                {'prompt':'八图追问','image_ids':sess_ids[:8],'client_request_id':'http-photo-8-codex'})
            self.assertEqual(st,202,raw);bridge.return_value.start.assert_called_once()
        with patch.object(codex_turns,'AppServerBridge') as bridge:
            st,raw=self.call(f'/api/sessions/{SID}/followup','POST',
                {'prompt':'九图追问','image_ids':sess_ids,'client_request_id':'http-photo-9-codex'})
            self.assertEqual(st,400,raw);bridge.assert_not_called()

        paths_8=[core_uploads.uploaded_image_path(SID,iid) for iid in sess_ids[:8]]
        text,quote,stage,images=core_prompts.presented_prompt(core_prompts.image_prompt('八图回显',paths_8))
        self.assertEqual(text,'八图回显')
        self.assertEqual(len(images),8)
        self.assertEqual(images[7],{'url':f'/api/sessions/{SID}/uploads/{sess_ids[7]}','alt':'图片 8'})

        # 3) Claude/CLI host followup (_handle_cli_host_followup) also accepts 8 and rejects 9
        claude_sid='33333333-4444-4555-8666-777777777777'
        self.board.sessions[claude_sid]={'session_id':claude_sid,'provider':'claude','title':'Claude会话',
            'status':'completed','updated_at':1,'last_activity_at':1,'cwd':str(self.folder)}
        claude_ids=[]
        for _ in range(9):
            st,raw=self.call(f'/api/sessions/{claude_sid}/uploads','POST',PNG,'image/png')
            self.assertEqual(st,201,raw)
            claude_ids.append(json.loads(raw)['image_id'])
        with patch.object(session_hosts,'owner',return_value={'provider':'claude','cwd':str(self.folder)}), \
             patch.object(cli_turn_runner,'build_claude_command',return_value=['/bin/claude','-p','--','x']), \
             patch.object(cli_turn_runner,'CliTurnRunner'):
            st,raw=self.call(f'/api/sessions/{claude_sid}/followup','POST',
                {'prompt':'Claude八图','image_ids':claude_ids[:8],'client_request_id':'http-photo-8-claude'})
            self.assertIn(st,(200,202),raw)
            st,raw=self.call(f'/api/sessions/{claude_sid}/followup','POST',
                {'prompt':'Claude九图','image_ids':claude_ids,'client_request_id':'http-photo-9-claude'})
            self.assertEqual(st,400,raw)

        # 4) Team collaboration followup accepts 8 images, rejects 9 and duplicates with readable error
        team_sid='44444444-5555-4666-8777-888888888888'
        self.board.sessions[team_sid]={'session_id':team_sid,'provider':'team','title':'协同会话',
            'status':'completed','updated_at':1,'last_activity_at':1,'cwd':str(self.folder)}
        team_ids=[]
        for _ in range(9):
            st,raw=self.call(f'/api/sessions/{team_sid}/uploads','POST',PNG,'image/png')
            self.assertEqual(st,201,raw)
            team_ids.append(json.loads(raw)['image_id'])
        with patch.object(teams,'is_team_session',side_effect=lambda sid: sid==team_sid), \
             patch.object(teams,'get_team_session',return_value={'state':{'status':'completed'}}), \
             patch.object(team_orchestrator,'is_team_run_active',return_value=False), \
             patch.object(team_orchestrator,'start_team_turn',return_value='http-photo-8-team') as start_team:
            st,raw=self.call(f'/api/sessions/{team_sid}/followup','POST',
                {'prompt':'协同八图','image_ids':team_ids[:8],'client_request_id':'http-photo-8-team'})
            self.assertEqual(st,202,raw)
            start_team.assert_called_once()
            self.assertEqual(len(start_team.call_args.kwargs['image_ids']),8)
            self.assertEqual(len(start_team.call_args.kwargs['image_paths']),8)

            st,raw=self.call(f'/api/sessions/{team_sid}/followup','POST',
                {'prompt':'协同九图','image_ids':team_ids,'client_request_id':'http-photo-9-team'})
            self.assertEqual(st,400,raw)
            self.assertEqual(json.loads(raw)['error'],'单次最多附 8 张图片')

            st,raw=self.call(f'/api/sessions/{team_sid}/followup','POST',
                {'prompt':'协同重复图','image_ids':[team_ids[0],team_ids[0]],'client_request_id':'http-photo-dup-team'})
            self.assertEqual(st,400,raw)
            self.assertEqual(json.loads(raw)['error'],'图片参数格式无效')

    def test_preview_frame_root_and_nested_paths(self):
        from tatai.web import auth as web_auth
        preview_src = (Path(__file__).resolve().parents[1] / 'web' / 'src' / 'preview-frame.html').read_bytes()
        self.assertEqual(web_routes.PREVIEW_FRAME_HTML, preview_src)
        unauth = web_auth.Principal(kind='unauthenticated', is_local=False, via='remote', authenticated=False)
        for path in ('/preview-frame.html', '/tasks/preview-frame.html', f'/tasks/{SID}/preview-frame.html'):
            self.assertIsNone(web_auth.authorize_request('GET', path, unauth, enforce=True), path)
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
            conn.request('GET', path, headers={'Origin': f'http://127.0.0.1:{self.port}'})
            resp = conn.getresponse()
            body = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            conn.close()
            self.assertEqual(resp.status, 200, path)
            self.assertIn(b'tower-preview-render', body, path)
            self.assertIn(b'data-tower-theme-defaults', body, path)
            self.assertIn(b'--card:#ffffff', body, path)
            self.assertIn(b'--chart-1:#2563eb', body, path)
            self.assertNotIn('x-frame-options', headers, path)
            self.assertIn('frame-ancestors http://127.0.0.1:* http://localhost:*', headers.get('content-security-policy', ''), path)
        self.assertIsNotNone(web_auth.authorize_request('GET', '/api/preview-frame.html', unauth, enforce=True))

    def test_mermaid_frame_root_and_nested_paths_use_isolated_csp(self):
        origins = f'http://127.0.0.1:{self.port} http://localhost:{self.port}'
        csp = (
            f"default-src 'none'; script-src {origins}; style-src 'unsafe-inline' {origins}; img-src data: blob:; "
            f"font-src data:; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors {origins}"
        )
        expected = (paths.ASSETS_DIR / 'mermaid-frame.html').read_bytes()
        with patch.object(self.board.auth, '_enforce_override', True):
            for path in ('/mermaid-frame.html', f'/tasks/{SID}/mermaid-frame.html'):
                with self.subTest(path=path), closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)) as conn:
                    conn.request('GET', path)
                    response = conn.getresponse()
                    body = response.read()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader('Content-Type'), 'text/html; charset=utf-8')
                    self.assertEqual(response.getheader('Content-Security-Policy'), csp)
                    self.assertIsNone(response.getheader('X-Frame-Options'))
                    self.assertEqual(body, expected)
                    self.assertIn(b'<link rel="stylesheet" href="/assets/mermaid-frame.css">', body)
                    self.assertIn(b'<script src="/assets/vendor/mermaid.min.js"></script>', body)
                    self.assertIn(b'<script src="/assets/mermaid-frame.js"></script>', body)
                    self.assertNotRegex(body, rb'<(?:script\s*>|style\b)')

            status, body = self.call('/api/mermaid-frame.html')
            self.assertEqual(status, 401)
            self.assertEqual(json.loads(body)['error'], 'authentication_required')
            self.assertEqual(self.call('/internal/mermaid-frame.html')[0], 403)

    def test_mermaid_frame_only_includes_valid_local_host_origins(self):
        # Exercise the frame's CSP builder independently of the board's existing Host gate.
        for host, allowed in (
            ('localhost', True),
            ('192.168.1.42:5312', True),
            ('tower.local:5312', True),
            ('[::1]:5312', True),
            ('[192.168.1.42]:5312', False),
            ('tower.local:65536', False),
            ('tower.example.com', False),
            ('8.8.8.8:5312', False),
            ('tower.local https://example.com', False),
            ("tower.local; script-src *", False),
            ('tower.local\r\nX-Test: injected', False),
        ):
            with self.subTest(host=host):
                handler = Mock(headers={'Host': host}, server=self.board)
                web_routes.get_mermaid_frame(handler, '/mermaid-frame.html', None)
                csp = handler.send_bytes.call_args[1]['extra_headers']['Content-Security-Policy']
                origins = [f'http://127.0.0.1:{self.port}', f'http://localhost:{self.port}']
                if allowed:
                    origins.append(f'http://{host}')
                self.assertTrue(csp.isascii())
                self.assertNotRegex(csp, r'[\r\n]')
                directives = dict(directive.strip().split(' ', 1) for directive in csp.split(';'))
                self.assertEqual(directives['script-src'].split(), origins)
                self.assertEqual(directives['style-src'].split(), ["'unsafe-inline'", *origins])
                self.assertEqual(directives['frame-ancestors'].split(), origins)

    def test_mermaid_frame_assets_are_served_without_authentication(self):
        assets = (
            ('mermaid-frame.js', 'text/javascript; charset=utf-8', 'public, max-age=86400'),
            ('mermaid-frame.css', 'text/css; charset=utf-8', 'public, max-age=86400'),
            ('vendor/mermaid.min.js', 'text/javascript; charset=utf-8', 'no-store'),
        )
        with patch.object(self.board.auth, '_enforce_override', True):
            for asset, mime, cache in assets:
                with self.subTest(asset=asset), closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)) as conn:
                    conn.request('GET', f'/assets/{asset}', headers={'Origin': 'null'})
                    response = conn.getresponse()
                    body = response.read()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader('Content-Type'), mime)
                    self.assertEqual(response.getheader('Cache-Control'), cache)
                    self.assertEqual(response.getheader('Cross-Origin-Resource-Policy'), 'cross-origin')
                    self.assertEqual(response.getheader('Access-Control-Allow-Origin'), '*')
                    self.assertEqual(body, (paths.ASSETS_DIR / asset).read_bytes())

            for path in ('/', '/api/sessions', '/mermaid-frame.html', '/assets/vendor/marked.umd.js', '/assets/vendor/purify.min.js'):
                with self.subTest(path=path), closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)) as conn:
                    conn.request('GET', path)
                    response = conn.getresponse()
                    response.read()
                    self.assertIsNone(response.getheader('Cross-Origin-Resource-Policy'))
                    self.assertIsNone(response.getheader('Access-Control-Allow-Origin'))

    def test_runtime_metrics_exposes_aiden_gateway_and_concurrency_lanes(self):
        fake_aiden = {
            'configured': True,
            'online': True,
            'base_url': 'http://127.0.0.1:4141/v1',
            'available_models': ['gpt-6.1-sol'],
            'cooldowns': {},
            'aiden_61_ready': True,
            'last_ensure_error': None,
        }
        with patch.object(app_server_bridge, 'aiden_gateway_runtime_status', return_value=fake_aiden), \
             closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)) as conn:
            conn.request('GET', '/api/runtime-metrics', headers={'X-Board-Token': self.board.token})
            response = conn.getresponse()
            status = response.status
            body = response.read()
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload['aiden_gateway'], fake_aiden)
        self.assertIn('concurrency_lanes', payload)
        lanes = payload['concurrency_lanes']
        self.assertTrue({'codex_bridge', 'codex_exec', 'antigravity', 'global_worker'} <= set(lanes.keys()))
        for pool in ('codex_bridge', 'codex_exec', 'antigravity', 'global_worker'):
            self.assertTrue({
                'active_worker', 'active_priority', 'active_total', 'queued',
                'limit_worker', 'limit_total', 'total_acquired', 'total_timeouts',
            } <= set(lanes[pool].keys()))


if __name__=='__main__':unittest.main()
