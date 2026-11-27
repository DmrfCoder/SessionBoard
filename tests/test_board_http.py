"""Run the standalone HTTP surface without opening a real host or sending messages."""
import base64
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import server
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes
from tatai.web.handlers import antigravity as antigravity_handlers
from tatai.web.handlers import claude as claude_handlers
from tatai.web.handlers import codex as codex_handlers
from tatai.web.handlers import followups as followup_handlers
import session_hosts
from tatai.core import board as core_board
from tatai.core import prompts as core_prompts
from tatai.core import uploads as core_uploads
from tatai.hosts.codex import turns as codex_turns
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

    def call(self,path,method='GET',payload=None,content_type='application/json'):
        conn=http.client.HTTPConnection('127.0.0.1',self.port,timeout=3)
        data=json.dumps(payload).encode() if payload is not None and content_type=='application/json' else payload
        headers={'Origin':f'http://127.0.0.1:{self.port}'}
        if data is not None:headers['Content-Type']=content_type
        conn.request(method,path,body=data,headers=headers)
        response=conn.getresponse();raw=response.read();conn.close()
        return response.status,raw

    def test_read_surfaces_and_removed_business_routes(self):
        for path in ['/','/assets/vendor/marked.umd.js','/health','/api/sessions','/api/models',
                     '/api/usage-limits',f'/api/sessions/{SID}/questions']:
            status,body=self.call(path);self.assertEqual(status,200,path)
        status,body=self.call('/health');self.assertEqual(json.loads(body)['service'],'session-board')
        status,body=self.call('/api/sessions');self.assertEqual(json.loads(body)['sessions'][0]['title'],'测试会话')
        for path in ['/internal/topic-context','/api/workflow-transfer',f'/api/sessions/{SID}/delivery']:
            self.assertEqual(self.call(path,'POST',{})[0],404,path)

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


if __name__=='__main__':unittest.main()
