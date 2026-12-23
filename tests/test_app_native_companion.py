"""Exercise lifecycle, actual framing and persistent deduplication locally."""
import contextlib
import json
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import os
from pathlib import Path
import unittest

NODE=shutil.which('node') or '/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node'
SCRIPT=Path(__file__).resolve().parents[1]/'scripts/app_native_companion.mjs'
SID='01a0cc22-5b77-79c0-a3e5-82ec137d2007'

class App:
    def __init__(self,path,response=None):
        self.path=path;self.requests=[];self.probes=0;self.stopped=False;self.reject_frames=False;self.response_gate=None;self.busy=False
        self.response=response or {'jsonrpc':'2.0','id':1,'result':{'success':True}}
        self.listener=socket.socket(socket.AF_UNIX);self.listener.bind(str(path));self.listener.listen();self.listener.settimeout(.1)
        self.thread=threading.Thread(target=self.receive,daemon=True);self.thread.start()
    def receive(self):
        while not self.stopped:
            try:client,_=self.listener.accept()
            except socket.timeout:continue
            except OSError:return
            with client:
                client.settimeout(2)
                try:
                    header=b''
                    while len(header)<4:
                        part=client.recv(4-len(header))
                        if not part:break  # Health probe: no tool invoked.
                        header+=part
                    if len(header)!=4:continue
                    size=struct.unpack('<I',header)[0];data=b''
                    while len(data)<size:
                        part=client.recv(size-len(data))
                        if not part:break
                        data+=part
                    request=json.loads(data)
                    if self.reject_frames:continue
                    if request.get('method') == 'tools/list':
                        self.probes += 1
                        reply={'jsonrpc':'2.0','id':1,'result':{'tools':[]}}
                    elif request.get('params',{}).get('tool') == 'read_thread':
                        sid=request['params']['arguments']['threadId']
                        state={'thread':{'id':sid,'kind':'codex','status':{'type':'active' if self.busy else 'idle'}},'turns':[]}
                        reply={'jsonrpc':'2.0','id':1,'result':{'success':True,'contentItems':[{'type':'inputText','text':json.dumps(state)}]}}
                    else:
                        self.requests.append(request)
                        if self.response_gate is not None:self.response_gate.wait(4)
                        reply=self.response
                    body=json.dumps(reply).encode();client.sendall(struct.pack('<I',len(body))+body)
                except (OSError,ValueError):pass
    def close(self):
        self.stopped=True;self.listener.close();self.thread.join(2)
        self.path.unlink(missing_ok=True)

@unittest.skipUnless(Path(NODE).is_file(),'Node runtime required')
class CompanionTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='relay-test-',dir='/tmp');self.directory=Path(self.temp.name)
        self.relay=self.directory/'native-relay-v2.sock';(self.directory/'token').write_text('fixture-token')
        self.apps=[];self.processes=[]
    def tearDown(self):
        for p in self.processes:
            if p.poll() is None:p.terminate();p.wait(5)
            p.stdin.close()
        for app in self.apps:app.close()
        self.temp.cleanup()
    def app(self,name='app',response=None):
        app=App(self.directory/(name+'.sock'),response);self.apps.append(app);return app
    def start(self,app,directory=None):
        data=directory or self.directory
        env={**os.environ,'CODEX_APP_TOOLS_PIPE_PATH':str(app.path),'PLUGIN_DATA':str(data),
             'NATIVE_RELAY_DATA_DIR':str(data),'BOARD_DATA_DIR':str(data)}
        p=subprocess.Popen([NODE,str(SCRIPT)],env=env,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        self.processes.append(p);return p
    def until(self,condition):
        deadline=time.monotonic()+7
        while time.monotonic()<deadline:
            if condition():return
            time.sleep(.03)
        self.fail('condition did not become true')
    def exchange(self,directory=None,token='fixture-token',**fields):
        request={'threadId':SID,'prompt':'authorized fixture','token':token,**fields}
        with socket.socket(socket.AF_UNIX) as client:
            relay=(directory/'native-relay-v2.sock') if directory else self.relay
            client.settimeout(6);client.connect(str(relay));client.sendall(json.dumps(request).encode()+b'\n')
            data=b''
            while b'\n' not in data:data+=client.recv(8192)
        return json.loads(data)
    def ready(self):return self.exchange(op='health')
    def test_native_request_includes_caller_source_and_health_is_read_only(self):
        app=self.app();self.start(app);self.until(self.relay.exists)
        self.assertEqual(self.ready()['status'],'ready');self.assertEqual(app.requests,[])
        self.assertTrue(self.exchange()['ok'])
        request=app.requests[0]
        self.assertEqual(request['params']['callerSource'],'codex')
        self.assertEqual(request['params']['arguments']['prompt'],'authorized fixture')
        self.assertEqual(request['params']['tool'],'send_message_to_thread')
    def test_parser_rejection_is_proven_unsent(self):
        app=self.app(response={'id':1,'error':{'code':-32602,'message':'Invalid app tool request'}})
        self.start(app);self.until(self.relay.exists);result=self.exchange()
        self.assertFalse(result['sent']);self.assertTrue(result['rejected'])
    def test_tool_error_is_still_ambiguous_and_never_resent(self):
        app=self.app(response={'id':1,'error':{'code':-32000,'message':'tool failed'}})
        self.start(app);self.until(self.relay.exists)
        first=self.exchange(requestId='event-ambiguous');second=self.exchange(requestId='event-ambiguous')
        self.assertTrue(first['sent']);self.assertFalse(first['rejected']);self.assertTrue(second['duplicate'])
        self.assertEqual(len(app.requests),1)
    def test_app_pipe_can_appear_after_companion_startup(self):
        from types import SimpleNamespace
        p=self.start(SimpleNamespace(path=self.directory/'late.sock'))
        time.sleep(.2);self.assertIsNone(p.poll());self.assertFalse(self.relay.exists())
        app=self.app('late');self.until(self.relay.exists)
        self.assertEqual(self.ready()['status'],'ready');self.assertEqual(app.requests,[])

    def test_eof_releases_socket_and_exits(self):
        app=self.app();p=self.start(app);self.until(self.relay.exists)
        p.stdin.close();p.wait(5);self.assertFalse(self.relay.exists())
    def test_app_restart_releases_old_owner_and_new_owner_takes_over(self):
        old=self.app('old');p=self.start(old);self.until(self.relay.exists)
        new=self.app('new');replacement=self.start(new)
        self.assertEqual(self.ready()['pid'],p.pid)
        old.close();self.until(lambda:p.poll() is not None)
        self.until(lambda:self.relay.exists() and self.ready()['pid']==replacement.pid)
        self.assertTrue(self.exchange(requestId='event-reconnect')['ok'])
        self.assertEqual(len(old.requests),0);self.assertEqual(len(new.requests),1)
    def test_success_receipt_survives_relay_restart_and_input_mismatch_rejected(self):
        app=self.app();p=self.start(app);self.until(self.relay.exists)
        self.assertTrue(self.exchange(requestId='event-accepted')['ok'])
        p.stdin.close();p.wait(5);self.start(app);self.until(self.relay.exists)
        result=self.exchange(requestId='event-accepted')
        self.assertTrue(result['ok']);self.assertTrue(result['duplicate']);self.assertEqual(len(app.requests),1)
        bad=self.exchange(requestId='event-accepted',prompt='different input')
        self.assertFalse(bad['ok']);self.assertEqual(len(app.requests),1)
    def test_concurrent_duplicate_clicks_send_only_one_tool_call(self):
        from concurrent.futures import ThreadPoolExecutor
        app=self.app();self.start(app);self.until(self.relay.exists)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(lambda _:self.exchange(requestId='event-concurrent'),range(12)))
        self.assertTrue(all(result['ok'] for result in results));self.assertEqual(len(app.requests),1)

    def test_uncertain_journal_after_crash_prevents_redispatch(self):
        app=self.app();self.start(app);self.until(self.relay.exists)
        # Simulate an interrupted send with the exact same persisted payload hash.
        self.exchange(requestId='event-crash')
        file=self.directory/'native-receipts/event-crash.json';record=json.loads(file.read_text())
        record['result']={'ok':False,'sent':True,'error':'interrupted'};file.write_text(json.dumps(record))
        result=self.exchange(requestId='event-crash');self.assertFalse(result['ok']);self.assertTrue(result['sent'])
        self.assertEqual(len(app.requests),1)


    def test_two_isolated_instances_share_one_app_without_socket_token_or_receipt_collision(self):
        app=self.app();first=self.start(app);self.until(self.relay.exists)
        other=self.directory/'independent';other.mkdir();(other/'token').write_text('other-token')
        second=self.start(app,other);self.until(lambda:(other/'native-relay-v2.sock').exists())
        self.assertEqual(self.ready()['pid'],first.pid)
        self.assertEqual(self.exchange(directory=other,token='other-token',op='health')['pid'],second.pid)
        self.assertFalse(self.exchange(directory=other,token='fixture-token')['ok'])
        self.assertEqual(app.requests,[])
        self.assertTrue(self.exchange(requestId='same-local-id')['ok'])
        self.assertTrue(self.exchange(directory=other,token='other-token',requestId='same-local-id')['ok'])
        self.assertEqual(len(app.requests),2)
        self.assertTrue((self.directory/'native-receipts/same-local-id.json').is_file())
        self.assertTrue((other/'native-receipts/same-local-id.json').is_file())
        first.stdin.close();first.wait(5)
        self.assertFalse(self.relay.exists())
        self.assertEqual(self.exchange(directory=other,token='other-token',op='health')['pid'],second.pid)
        self.assertTrue(self.exchange(directory=other,token='other-token',requestId='after-other-stop')['ok'])

    def test_connect_only_pipe_does_not_claim_verified_native_health(self):
        app=self.app();self.start(app);self.until(self.relay.exists)
        # A real peer authorizer can accept a socket and close every request.
        app.reject_frames=True
        value=self.ready()
        self.assertTrue(value['app_socket_connected'])
        self.assertFalse(value['native_peer_verified'])
        self.assertFalse(value['app_connected'])
        self.assertEqual(value['status'],'reconnecting')

    def test_different_requests_cannot_dispatch_concurrently_to_same_target(self):
        from concurrent.futures import ThreadPoolExecutor
        app=self.app();app.response_gate=threading.Event();self.start(app);self.until(self.relay.exists)
        with ThreadPoolExecutor(max_workers=1) as pool:
            first=pool.submit(lambda:self.exchange(requestId='first-request'))
            self.until(lambda:len(app.requests)==1)
            second=self.exchange(requestId='second-request')
            self.assertFalse(second['sent']);self.assertTrue(second['busy'])
            app.response_gate.set();self.assertTrue(first.result()['ok'])
        self.assertEqual(len(app.requests),1)

    def test_actual_host_busy_prevents_native_dispatch_without_other_project_state(self):
        app=self.app();app.busy=True;self.start(app);self.until(self.relay.exists)
        result=self.exchange(requestId='busy-host-state')
        self.assertFalse(result['sent']);self.assertTrue(result['busy']);self.assertEqual(app.requests,[])
        app.busy=False
        self.assertTrue(self.exchange(requestId='busy-host-state')['ok'])
        self.assertEqual(len(app.requests),1)

    def test_uninstall_shutdown_and_tombstone_never_revive_or_stop_other_instance(self):
        app=self.app();first=self.start(app);self.until(self.relay.exists)
        other=self.directory/'other-project';other.mkdir();(other/'token').write_text('other-token')
        second=self.start(app,other);self.until(lambda:(other/'native-relay-v2.sock').exists())
        health=self.ready();self.assertEqual(health['data_dir'],str(self.directory));self.assertEqual(health['pending_requests'],0)
        (self.directory/'service-disabled.json').write_text('{"disabled":true}')
        self.assertTrue(self.ready()['disabled'])
        blocked=self.exchange(requestId='disabled-no-send')
        self.assertFalse(blocked['sent']);self.assertTrue(blocked['disabled']);self.assertEqual(app.requests,[])
        stopped=self.exchange(op='shutdown')
        self.assertTrue(stopped['shutdown']);self.assertEqual(stopped['data_dir'],str(self.directory))
        first.wait(5);self.assertFalse(self.relay.exists())
        revived=self.start(app);revived.wait(5);self.assertEqual(revived.returncode,0);self.assertFalse(self.relay.exists())
        self.assertEqual(self.exchange(directory=other,token='other-token',op='health')['pid'],second.pid)
        self.assertTrue(self.exchange(directory=other,token='other-token',requestId='surviving-instance')['ok'])

    def test_authenticated_shutdown_refuses_pending_native_request(self):
        from concurrent.futures import ThreadPoolExecutor
        app=self.app();app.response_gate=threading.Event();process=self.start(app);self.until(self.relay.exists)
        with ThreadPoolExecutor(max_workers=1) as pool:
            request=pool.submit(lambda:self.exchange(requestId='pending-native'))
            self.until(lambda:len(app.requests)==1)
            refused=self.exchange(op='shutdown')
            self.assertFalse(refused['ok']);self.assertGreater(refused['pending_requests'],0)
            self.assertIsNone(process.poll());self.assertTrue(self.relay.exists())
            app.response_gate.set();self.assertTrue(request.result()['ok'])
        self.assertTrue(self.exchange(op='shutdown')['shutdown']);process.wait(5)

    def test_standby_exits_after_consecutive_stale_app_pipe_probe_failures(self):
        live=self.app('live');owner=self.start(live);self.until(self.relay.exists)
        self.assertEqual(self.ready()['pid'],owner.pid)
        stale_app=self.app('stale');standby=self.start(stale_app)
        # Let standby observe the live appPipe before stopping listener without unlinking socket file.
        time.sleep(0.3)
        self.assertIsNone(standby.poll())
        stale_app.stopped=True;stale_app.listener.close();stale_app.thread.join(2)
        self.assertTrue(stale_app.path.exists())
        # Standby must detect 3 consecutive failed probes and exit cleanly without disturbing owner.
        self.until(lambda:standby.poll() is not None)
        self.assertEqual(standby.returncode,0)
        self.assertIsNone(owner.poll())
        self.assertEqual(self.ready()['pid'],owner.pid)
        self.assertTrue(self.exchange(requestId='owner-still-healthy')['ok'])

    def test_standby_exits_when_host_closes_stdin(self):
        app=self.app('shared');owner=self.start(app);self.until(self.relay.exists)
        standby=self.start(app)
        time.sleep(0.2)
        self.assertIsNone(standby.poll())
        standby.stdin.close()
        self.until(lambda:standby.poll() is not None)
        self.assertEqual(standby.returncode,0)
        self.assertIsNone(owner.poll())
        self.assertEqual(self.ready()['pid'],owner.pid)
