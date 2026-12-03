"""Actual loopback routing and privacy for TRAE native Hook events."""
from contextlib import closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import error,request

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import server
from tatai.web import handler as web_handler
import session_hosts as hosts
import trae_hook_dispatch


class TraeHTTPTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        directory=Path(temporary.name)
        for name,value in [('DATA_DIR',directory),('DB',directory/'session-hosts.sqlite3')]:
            p=patch.object(hosts,name,value);p.start();self.addCleanup(p.stop)
        self.board=ThreadingHTTPServer(('127.0.0.1',0),web_handler.Handler)
        self.board.token='test-token';self.board.lock=threading.RLock()
        self.board.sessions={};self.board.excluded_sessions=set()
        self.thread=threading.Thread(target=self.board.serve_forever,daemon=True);self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.board.shutdown();self.board.server_close();self.thread.join()

    def post(self,payload,token='test-token',origin=None):
        headers={'Content-Type':'application/json','X-Board-Token':token,'Host':'127.0.0.1'}
        if origin:headers['Origin']=origin
        req=request.Request('http://127.0.0.1:'+str(self.board.server_port)+'/internal/trae-hooks',
            json.dumps(payload).encode(),headers,method='POST')
        try:
            with request.urlopen(req,timeout=3) as response:
                return response.status,json.load(response)
        except error.HTTPError as exc:
            code=exc.code;exc.close();return code,None

    def test_local_authentication_precedes_native_registration(self):
        raw={'hook_event_name':'UserPromptSubmit','session_id':'0123456789abcdef01234567','prompt':'请求'}
        with patch.object(trae_hook_dispatch,'dispatch') as dispatch:
            self.assertEqual(self.post(raw,token='wrong')[0],403)
            self.assertEqual(self.post(raw,origin='https://example.com')[0],403)
            dispatch.assert_not_called()
        self.assertFalse(hosts.DB.exists())

    def test_real_native_ids_are_adapted_and_platform_metadata_reaches_board(self):
        raw={'hook_event_name':'UserPromptSubmit','session_id':'0123456789abcdef01234567',
             'prompt':'原始请求','cwd':'/isolated/workspace','agent_type':'solo_agent'}
        event=hosts.normalize_trae(raw)
        with patch.object(trae_hook_dispatch,'dispatch',return_value=(event,None)) as dispatch:
            status,value=self.post(raw)
            dispatch.assert_called_once_with(raw)
        self.assertEqual(status,200);self.assertEqual(value['session_id'],event['session_id'])
        task=self.board.sessions[event['session_id']]
        self.assertEqual(task['provider'],'trae')
        self.assertEqual(task['native_session_id'],raw['session_id'])
        self.assertEqual(task['status'],'running')
        self.assertEqual(task['project_name'],'workspace')
        self.assertEqual(task['title'],'原始请求')

    def test_stop_hook_completes_session_and_stray_pre_tool_use_ignored(self):
        self.assertTrue(trae_hook_dispatch.blocked({'decision':'block','reason':'follow-up'}))
        self.assertFalse(trae_hook_dispatch.blocked(None))
        self.assertFalse(trae_hook_dispatch.blocked({}))
        self.assertFalse(trae_hook_dispatch.blocked({'decision':'allow'}))
        self.board.followups={}
        self.board.event_seq=0
        self.board.bump_event_seq=lambda: setattr(self.board,'event_seq',self.board.event_seq+1)
        native_id='abcdef0123456789abcdef01'
        st,val=self.post({'hook_event_name':'UserPromptSubmit','session_id':native_id,
                          'prompt':'执行任务','cwd':'/isolated/workspace','agent_type':'solo_agent'})
        self.assertEqual(st,200)
        sid=val['session_id']
        self.assertEqual(self.board.sessions[sid]['status'],'running')
        st,val=self.post({'hook_event_name':'Stop','session_id':native_id,
                          'last_assistant_message':'已完成','cwd':'/isolated/workspace','agent_type':'solo_agent'})
        self.assertEqual(st,200)
        self.assertEqual(self.board.sessions[sid]['status'],'completed')
        # Stray PreToolUse after Stop (no open turn -> turn_id is None) must not revert status to running.
        st,_=self.post({'hook_event_name':'PreToolUse','session_id':native_id,
                        'cwd':'/isolated/workspace','agent_type':'solo_agent'})
        self.assertEqual(st,200)
        self.assertEqual(self.board.sessions[sid]['status'],'completed')

    def test_reconcile_observed_status_converges_closed_trae_turn(self):
        from tatai.hosts.codex import watch as codex_watch
        self.board.event_seq=0
        self.board.bump_event_seq=lambda: setattr(self.board,'event_seq',self.board.event_seq+1)
        native_id='fedcba9876543210fedcba98'
        ev=hosts.normalize_trae({'hook_event_name':'UserPromptSubmit','session_id':native_id,
                                 'prompt':'挂起任务','cwd':'/isolated/workspace','agent_type':'solo_agent'})
        sid=ev['session_id']
        hosts.finish(hosts.normalize_trae({'hook_event_name':'Stop','session_id':native_id,
                                           'last_assistant_message':'ok','cwd':'/isolated/workspace','agent_type':'solo_agent'}))
        self.board.sessions[sid]={'session_id':sid,'provider':'trae','status':'running','updated_at':100.0}
        with patch.object(codex_watch,'_trae_app_running',return_value=True), \
             patch.object(codex_watch,'persist_observed') as persist_mock:
            codex_watch.reconcile_observed_status(self.board)
        self.assertEqual(self.board.sessions[sid]['status'],'completed')
        self.assertEqual(self.board.sessions[sid]['last_event'],'host_turn_closed')
        self.assertEqual(self.board.event_seq,1)
        persist_mock.assert_called_once_with(self.board)


if __name__=='__main__':unittest.main()
