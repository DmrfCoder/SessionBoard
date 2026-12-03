"""Run the standalone HTTP surface without opening a real host or sending messages."""
import base64
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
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
from tatai.core import teams
from tatai.core import uploads as core_uploads
from tatai.hosts.codex import turns as codex_turns
from tatai.remote.peer_hub import PeerStore
from tatai import paths, storage
import cli_turn_runner

SID='01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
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

    def test_read_surfaces_and_removed_business_routes(self):
        for path in ['/','/assets/vendor/marked.umd.js','/health','/api/sessions','/api/models',
                     '/api/usage-limits',f'/api/sessions/{SID}/questions']:
            status,body=self.call(path);self.assertEqual(status,200,path)
        status,body=self.call('/health');self.assertEqual(json.loads(body)['service'],'session-board')
        status,body=self.call('/api/sessions');self.assertEqual(json.loads(body)['sessions'][0]['title'],'测试会话')
        for path in ['/internal/topic-context','/api/workflow-transfer',f'/api/sessions/{SID}/delivery']:
            self.assertEqual(self.call(path,'POST',{})[0],404,path)

    def test_sessions_project_worker_activity_only_while_team_is_running(self):
        worker_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6af'
        other_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6b0'
        preset = next(p for p in teams.default_seed_presets() if p['id'] == 'daily-dev')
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
            bridge.return_value.proceed.set.assert_called_once();self.assertEqual(bridge.return_value.prompt,'新任务')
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


if __name__=='__main__':unittest.main()
