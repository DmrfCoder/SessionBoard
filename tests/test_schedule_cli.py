"""Standalone schedule CLI, authenticated loopback only and plugin parity."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('tower_schedule', ROOT / 'scripts/tower_schedule.py')
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)
JOB = 'sched_0123456789ab'


class ScheduleCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        (self.folder / 'token').write_text('fake-token')
        (self.folder / 'token').chmod(0o600)
        self.calls = []
        self.response_status = 200
        self.response = {'job': {'job_id': JOB, 'name': '测试', 'next_run_at': 1700000000}}
        outer = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def handle_request(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                outer.calls.append((self.command, self.path, dict(self.headers), json.loads(body) if body else None))
                self.send_response(outer.response_status)
                self.end_headers()
                self.wfile.write(json.dumps(outer.response).encode())
            do_GET = do_POST = do_PUT = handle_request
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def run_cli(self, *args, **env):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env), patch.object(cli, 'data_directories', return_value=[self.folder]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(['--port', str(self.server.server_port), *args])
        return code, out.getvalue(), err.getvalue()

    def test_all_commands_routes_and_auth(self):
        cases = [('create', ['--name', '提醒', '--in', '10m'], 'POST', '/api/schedules'),
                 ('list', [], 'GET', '/api/schedules'), ('get', [JOB], 'GET', '/api/schedules/'+JOB),
                 ('update', [JOB, '--name', '更新'], 'PUT', '/api/schedules/'+JOB),
                 ('preview', ['--every', '5m'], 'POST', '/api/schedules/preview'),
                 ('runs', [], 'GET', '/api/schedules/runs'), ('runs', [JOB], 'GET', '/api/schedules/'+JOB+'/runs')]
        cases += [(cmd, [JOB], 'POST', '/api/schedules/'+JOB+'/'+cmd) for cmd in ('pause','resume','delete','run-now')]
        for cmd, args, method, route in cases:
            with self.subTest(cmd=cmd,args=args):
                self.assertEqual(self.run_cli(cmd,*args)[0],0)
                m,p,h,body=self.calls[-1]
                self.assertEqual(m,method);self.assertEqual(p.split('?')[0],route)
                self.assertEqual(h['X-Board-Token'],'fake-token');self.assertNotIn('Origin',h)

    def test_duration_and_inheritance_json(self):
        for text,n in [('30s',30),('10m',600),('2h',7200),('1d',86400)]:
            self.assertEqual(cli.duration(text),n)
        code,out,_=self.run_cli('create','--json','{"spawn_depth":0,"target_kind":"session_followup"}','--in','30s','--format','json',TOWER_SCHEDULE_SPAWN_DEPTH='1')
        self.assertEqual(code,0);self.assertEqual(json.loads(out)['job']['job_id'],JOB)
        self.assertEqual(self.calls[-1][3]['spawn_depth'],1)
        self.assertEqual(self.calls[-1][3]['delay_seconds'],30)
        for bad in ('-1s','1.5h','2w','0s'):
            with self.assertRaises(Exception):cli.duration(bad)

    def test_json_file_and_script_payload(self):
        p=self.folder/'job.json';p.write_text('{"name":"原名"}')
        script=self.folder/'check.py';script.write_text('print("ok")')
        self.assertEqual(self.run_cli('create','--json-file',str(p),'--name','新名','--every','5m','--target-kind','script_check','--script-type','py','--script-file',str(script))[0],0)
        data=self.calls[-1][3]
        self.assertEqual(data['name'],'新名');self.assertEqual(data['script_content'],'print("ok")')
        self.assertEqual(data['target_config']['script_type'],'py')

    def test_auth_and_redirect_fail_without_leaking(self):
        for status in (401,403,302):
            self.response_status=status
            code,_,err=self.run_cli('list')
            self.assertEqual(code,1);self.assertIn(str(status),err)
            self.assertNotIn('fake-token',err)

    def test_token_permissions_symlink_and_invalid_id_zero_network(self):
        token=self.folder/'token'
        token.chmod(0o644)
        self.assertEqual(self.run_cli('list')[0],1);self.assertEqual(self.calls,[])
        token.chmod(0o600);token.rename(self.folder/'real');token.symlink_to(self.folder/'real')
        self.assertEqual(self.run_cli('list')[0],1);self.assertEqual(self.calls,[])
        self.assertEqual(self.run_cli('get','../../etc/passwd')[0],1);self.assertEqual(self.calls,[])

    def test_text_result_and_create_requires_receipt(self):
        code,out,_=self.run_cli('create','--in','1m')
        self.assertEqual(code,0);self.assertIn('job_id='+JOB,out);self.assertIn('next_run_at=',out)
        self.response={'ok':True}
        self.assertEqual(self.run_cli('create','--in','1m')[0],1)
        self.assertEqual(self.run_cli('create','--json','[]')[0],1)

    def test_environment_discovery_and_default_port(self):
        with patch.dict(os.environ, {'TOWER_DATA_DIR':str(self.folder), 'TOWER_PORT':str(self.server.server_port)}, clear=True), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.data_directories()[0],self.folder.resolve())
            self.assertEqual(cli.main(['list']),0)
        with patch.dict(os.environ, {}, clear=True), patch.object(cli,'request',return_value={'jobs':[]}) as req, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(['list']),0)
            self.assertEqual(req.call_args.args[0],50544)
            self.assertIn('暂无记录',out.getvalue())

    def test_plugin_byte_parity(self):
        source=(ROOT/'scripts/tower_schedule.py').read_bytes()
        skills=[]
        for name in ('session-board','session-board-claude','session-board-antigravity'):
            plugin=ROOT/'plugins'/name
            self.assertEqual((plugin/'scripts/tower_schedule.py').read_bytes(),source)
            skills.append((plugin/'skills/tower-schedule/SKILL.md').read_bytes())
        self.assertEqual(skills[0],skills[1]);self.assertEqual(skills[0],skills[2])


if __name__=='__main__':unittest.main()
