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

    def test_redeliver_transfer_requests_and_auth(self):
        cases = [
            (('redeliver', JOB), 'redeliver', {'allow_unarchive': False, 'allow_restore_worktree': False}),
            (('redeliver', JOB, '--allow-unarchive', '--allow-restore-worktree'), 'redeliver',
             {'allow_unarchive': True, 'allow_restore_worktree': True}),
            (('transfer', JOB, '--target-session-id', 'target'), 'transfer', {'target_session_id': 'target'}),
            (('transfer', JOB, '--new-session'), 'transfer', {'new_session': True}),
            (('transfer', JOB, '--new-session', '--host', 'claude', '--cwd', '/tmp/project'), 'transfer',
             {'new_session': True, 'host': 'claude', 'cwd': '/tmp/project'}),
        ]
        for args, action, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(self.run_cli(*args)[0], 0)
                method, path, headers, body = self.calls[-1]
                self.assertEqual((method, path), ('POST', '/api/schedules/' + JOB + '/' + action))
                self.assertEqual(body, expected)
                self.assertEqual(headers['X-Board-Token'], 'fake-token')
        for args in (('redeliver', '../../bad'),
                     ('transfer', JOB, '--target-session-id', 'target', '--host', 'codex'),
                     ('transfer', JOB, '--target-session-id', ' ')):
            self.assertEqual(self.run_cli(*args)[0], 1)
        for args in (('transfer', JOB), ('transfer', JOB, '--target-session-id', 'target', '--new-session')):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.parser().parse_args(args)

    def test_callback_pending_filter_and_condition_guidance(self):
        self.assertEqual(self.run_cli('list', '--status', 'callback_pending')[0], 0)
        self.assertIn('status=callback_pending', self.calls[-1][1])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.parser().parse_args(['watch', '--help'])
        self.assertIn('observe', out.getvalue())
        self.assertIn('exit_zero', out.getvalue())
        copies = [ROOT / 'plugins' / name / 'skills/tower-schedule/SKILL.md'
                  for name in ('session-board', 'session-board-claude', 'session-board-antigravity')]
        self.assertEqual(copies[0].read_bytes(), copies[1].read_bytes())
        self.assertEqual(copies[0].read_bytes(), copies[2].read_bytes())
        for term in ('callback_pending', 'redeliver', 'transfer', '--condition observe'):
            self.assertIn(term, copies[0].read_text())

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

    def watch_request(self, *options, **env):
        with patch.dict(os.environ, env, clear=True):
            return cli.command_request(cli.parser().parse_args(['watch', *options]))

    def test_watch_periodic_defaults_fixed_and_backoff(self):
        options = ('--session-id', 's', '--prompt', '检查已有审批单')
        data = self.watch_request(*options)[2]
        self.assertEqual((data['job_kind'], data['target_kind'], data['schedule_kind']),
                         ('async_watch', 'session_followup', 'interval'))
        self.assertEqual((data['interval_seconds'], data['max_wakeups']), (180, 24))
        self.assertEqual(data['watch_meta']['backoff_intervals'], [180, 300, 600])
        self.assertNotIn('preflight', data)
        self.assertNotIn('script_content', data)
        data = self.watch_request(*options, '--every', '5m')[2]
        self.assertEqual(data['interval_seconds'], 300)
        self.assertNotIn('backoff_intervals', data['watch_meta'])
        data = self.watch_request(*options, '--backoff', ' 1m, 3m,10m ')[2]
        self.assertEqual(data['interval_seconds'], 60)
        self.assertEqual(data['watch_meta']['backoff_intervals'], [60, 180, 600])
        data = self.watch_request(*options, '--every', '2m', '--backoff', '3m,5m,10m')[2]
        self.assertEqual(data['interval_seconds'], 120)
        self.assertEqual(data['watch_meta']['backoff_intervals'], [180, 300, 600])
        data = self.watch_request(*options, '--json', '{"watch_meta":{"backoff_intervals":[30,3600]}}')[2]
        self.assertEqual(data['interval_seconds'], 30)
        data = self.watch_request(*options, '--json', '{"schedule_kind":"interval","interval_seconds":240}')[2]
        self.assertEqual(data['interval_seconds'], 240)
        self.assertNotIn('backoff_intervals', data['watch_meta'])

    def test_watch_periodic_budget_and_backoff_validation(self):
        options = ('--session-id', 's', '--prompt', 'p')
        for budget in (1, 21, 24, 48):
            self.assertEqual(self.watch_request(*options, '--max-wakeups', str(budget))[2]['max_wakeups'], budget)
        for budget in (0, 49):
            with self.assertRaises(cli.ScheduleError):
                self.watch_request(*options, '--max-wakeups', str(budget))
        for mode in (['--in', '1m'], ['--script-type', 'sh'], ['--watch-session', 'other']):
            self.assertEqual(self.watch_request(*options, *mode, '--max-wakeups', '20')[2]['max_wakeups'], 20)
            with self.assertRaises(cli.ScheduleError):
                self.watch_request(*options, *mode, '--max-wakeups', '21')
            with self.assertRaises(cli.ScheduleError):
                self.watch_request(*options, *mode, '--backoff', '3m,5m')
        for value in ('', '3m,', ',3m', '29s', '3601s', 'bad', ','.join(['30s'] * 9)):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.watch_request(*options, '--backoff', value)
        self.assertEqual(cli.backoff_durations(','.join(['30s'] * 8)), [30] * 8)
        for value in ([], [True], [29], [3601], ['180'], '3m', [30] * 9):
            with self.assertRaises(cli.ScheduleError):
                self.watch_request(*options, '--json', json.dumps({'watch_meta': {'backoff_intervals': value}}))

    def test_watch_once_json_timing_remains_legacy(self):
        for timing in ({'run_at': '2030-01-01T00:00:00Z'}, {'delay_seconds': 600}):
            data = self.watch_request('--session-id', 's', '--prompt', 'p', '--json', json.dumps(timing))[2]
            self.assertEqual((data['schedule_kind'], data['max_wakeups']), ('once', 8))
            self.assertNotIn('interval_seconds', data)
            self.assertNotIn('backoff_intervals', data['watch_meta'])

    def test_watch_control_tags_do_not_leak_to_titles_or_previews(self):
        import sys
        with patch.object(sys, 'path', [str(ROOT / 'scripts'), *sys.path]):
            from tatai.core.prompts import clean_automatic_title, presented_prompt, strip_prompt_prefixes
        for tag in ('<tower-watch-still-waiting summary="审核中" />',
                    "<tower-watch-still-waiting summary='进度 > 50%' />", '<tower-watch-done />'):
            text = '检查审批' + tag
            self.assertEqual(clean_automatic_title(text), '检查审批')
            self.assertEqual(presented_prompt(text)[0], '检查审批')
            self.assertEqual(strip_prompt_prefixes(text), '检查审批')
        for tag in ('<tower-watch-still-waiting summary="审', '<tower-watch-done', '<tower-watch-still…'):
            self.assertEqual(clean_automatic_title('检查审批' + tag), '检查审批')

    def test_watch_predicate_defaults_and_overrides(self):
        script = self.folder / 'check.py'
        script.write_text('print("ready")')
        method, path, data = self.watch_request('--script-file', str(script), '--session-id', 'original',
            '--prompt', '拉取已有作业', '--summary', '等待结果', '--external-ids', ' a,b,a, ,b ',
            '--artifact-paths', ' /tmp/a, ,/tmp/b ', '--stage', 'query', '--next-action', 'fetch', '--dedupe-key', 'query')
        self.assertEqual((method, path), ('POST', '/api/schedules'))
        self.assertEqual((data['job_kind'], data['target_kind'], data['schedule_kind']), ('async_watch', 'script_check', 'interval'))
        self.assertEqual((data['interval_seconds'], data['ttl_seconds'], data['max_wakeups']), (120, 14400, 8))
        self.assertEqual(data['chain_ttl_seconds'], 28800)
        self.assertIs(data['preflight'], True)
        config = data['target_config']
        self.assertEqual((config['script_type'], config['condition']), ('py', 'exit_zero'))
        self.assertNotIn('session_id', config)
        self.assertEqual(config['escalate_target'], {'target_kind': 'session_followup', 'target_config': {'session_id': 'original', 'prompt': '拉取已有作业'}})
        self.assertEqual(data['watch_meta']['external_ids'], ['a', 'b'])
        self.assertEqual(data['watch_meta']['artifact_paths'], ['/tmp/a', '/tmp/b'])
        _, _, data = self.watch_request('--script-type', 'sh', '--session-id', 's', '--prompt', 'p', '--every', '5m',
            '--condition', 'stdout_regex', '--pattern', 'ready', '--timeout-seconds', '10', '--cwd', '/tmp', '--ttl', '2h', '--max-wakeups', '4')
        self.assertEqual((data['interval_seconds'], data['ttl_seconds'], data['max_wakeups']), (300, 7200, 4))
        self.assertEqual(data['target_config']['pattern'], 'ready')
        self.assertEqual(data['target_config']['timeout_seconds'], 10)
        self.assertEqual(data['target_config']['cwd'], '/tmp')
        _, _, data = self.watch_request('--json', json.dumps({'script_content': 'exit 0',
            'target_config': {'script_type': 'sh', 'escalate_target': {'target_kind': 'session_followup',
                'target_config': {'session_id': 's', 'prompt': 'p'}}}}))
        self.assertEqual(data['interval_seconds'], 120)
        self.assertEqual(data['target_config']['condition'], 'exit_zero')

    def test_watch_chain_ttl_defaults_overrides_and_validation(self):
        options = ('--in', '1m', '--session-id', 's', '--prompt', 'p')
        for extra, expected in (([], 28800), (['--ttl', '12h'], 43200),
                                (['--chain-ttl', '24h'], 86400),
                                (['--ttl', '12h', '--chain-ttl', '8h'], 28800),
                                (['--json', '{"chain_ttl_seconds":36000}'], 36000),
                                (['--json', '{"ttl_seconds":43200}'], 43200),
                                (['--json', '{"chain_ttl_seconds":36000}', '--chain-ttl', '10h'], 36000)):
            with self.subTest(extra=extra):
                self.assertEqual(self.watch_request(*options, *extra)[2]['chain_ttl_seconds'], expected)
        for extra in (['--chain-ttl', '30s'], ['--chain-ttl', '2d'],
                      ['--json', '{"chain_ttl_seconds":true}'],
                      ['--json', '{"chain_ttl_seconds":"28800"}']):
            with self.subTest(extra=extra), self.assertRaises(cli.ScheduleError):
                self.watch_request(*options, *extra)

    def test_extend_defaults_overrides_receipts_and_invalid_budgets(self):
        for extra, expected in (([], (14400, 6)), (['--by', '8h', '--add-wakeups', '0'], (28800, 0)),
                                (['--by', '5m', '--add-wakeups', '20'], (300, 20)),
                                (['--by', '24h'], (86400, 6))):
            with self.subTest(extra=extra):
                code, out, _ = self.run_cli('extend', JOB, *extra)
                self.assertEqual(code, 0)
                self.assertIn('job_id=' + JOB, out)
                method, path, _, data = self.calls[-1]
                self.assertEqual((method, path), ('POST', '/api/schedules/' + JOB + '/extend'))
                self.assertEqual(data, {'extend_seconds': expected[0], 'extend_wakeups': expected[1]})
        code, out, _ = self.run_cli('extend', JOB, '--format', 'json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['job']['job_id'], JOB)
        self.calls.clear()
        for extra in (['--by', '299s'], ['--by', '2d'], ['--add-wakeups', '-1'], ['--add-wakeups', '21']):
            with self.subTest(extra=extra):
                self.assertEqual(self.run_cli('extend', JOB, *extra)[0], 1)
        self.assertEqual(self.run_cli('extend', '../../bad')[0], 1)
        self.assertEqual(self.calls, [])
        self.response_status = 409
        self.response = {'error': '整链不可续期'}
        code, _, err = self.run_cli('extend', JOB)
        self.assertEqual(code, 1)
        self.assertIn('409', err)
        self.assertIn('整链不可续期', err)

    def test_watch_relay_json_and_causal_inheritance(self):
        raw = {'spawn_depth': 8, 'root_run_id': 'json-root', 'ttl_seconds': 3600,
               'max_wakeups': 3, 'watch_meta': {'parent_job_id': 'wrong'},
               'target_config': {'session_id': 's', 'prompt': 'p'}}
        method, path, data = self.watch_request('--json', json.dumps(raw), '--in', '10m', '--root-run-id', 'explicit',
            TOWER_SCHEDULE_ROOT_RUN_ID='chain', TOWER_SCHEDULE_SPAWN_DEPTH='2',
            TOWER_SCHEDULE_JOB_ID=JOB, TOWER_SCHEDULE_RUN_ID='srun_0123456789abcdef')
        self.assertEqual((method, path), ('POST', '/api/schedules'))
        self.assertEqual((data['target_kind'], data['schedule_kind'], data['delay_seconds']), ('session_followup', 'once', 600))
        self.assertEqual((data['root_run_id'], data['spawn_depth']), ('chain', 8))
        self.assertEqual((data['ttl_seconds'], data['max_wakeups']), (3600, 3))
        self.assertEqual(data['watch_meta']['parent_job_id'], JOB)
        self.assertEqual(data['watch_meta']['parent_run_id'], 'srun_0123456789abcdef')
        p = self.folder / 'watch.json'; p.write_text(json.dumps(raw))
        _, _, data = self.watch_request('--json-file', str(p), '--at', '2030-01-01T00:00:00Z', '--root-run-id', 'explicit')
        self.assertEqual(data['root_run_id'], 'explicit')
        _, _, data = self.watch_request('--json', json.dumps(raw), '--in', '1m', '--spawn-depth', '1', TOWER_SCHEDULE_SPAWN_DEPTH='4')
        self.assertEqual(data['spawn_depth'], 4)

    def test_watch_preflight_override_and_http_diagnostics(self):
        options = ('--script-type', 'sh', '--session-id', 's', '--prompt', 'p')
        self.assertIs(self.watch_request(*options, '--no-preflight')[2]['preflight'], False)
        self.assertIs(self.watch_request(*options, '--json', '{"preflight":false}')[2]['preflight'], False)
        self.assertNotIn('preflight', self.watch_request('--in', '1m', '--session-id', 's', '--prompt', 'p')[2])
        for status, outcome in ((422, 'probe_error'), (409, 'triggered')):
            self.response_status = status
            self.response = {'error': '预检拒绝', 'preflight': {'outcome': outcome, 'exit_code': 2,
                'stderr_tail': 'SyntaxError: invalid syntax', 'stdout_tail': 'heartbeat'}}
            code, _, err = self.run_cli('watch', *options)
            self.assertEqual(code, 1)
            for expected in (str(status), outcome, 'exit_code=2', 'SyntaxError', 'heartbeat'):
                self.assertIn(expected, err)

    def test_observe_condition_and_preflight_timeout(self):
        options = ('--script-type', 'sh', '--session-id', 's', '--prompt', 'p', '--condition', 'observe')
        data = self.watch_request(*options)[2]
        self.assertEqual(data['target_config']['condition'], 'observe')
        self.assertIs(data['preflight'], True)
        original = cli.http.client.HTTPConnection
        with patch.object(cli.http.client, 'HTTPConnection', wraps=original) as conn:
            self.assertEqual(self.run_cli('watch', *options)[0], 1)  # fixture has no watch expiry receipt
            self.assertEqual(conn.call_args.kwargs['timeout'], 60)
            self.run_cli('list')
            self.assertEqual(conn.call_args.kwargs['timeout'], 15)
        self.response_status = 422
        self.response = {'error': '观测预检失败', 'preflight': {'outcome': 'probe_error',
            'verdict': 'probe_error', 'state_key': 'ERROR_PARSE', 'reason': '返回无效JSON'}}
        code, _, err = self.run_cli('watch', *options)
        self.assertEqual(code, 1)
        for expected in ('verdict=probe_error', 'state_key=ERROR_PARSE', 'reason=返回无效JSON'):
            self.assertIn(expected, err)

    def test_watch_invalid_modes_and_budgets(self):
        for options in (['--cron', '* * * * *'], ['--target-kind', 'new_session'], ['--in', '2m', '--target-kind', 'new_session'],
                        ['--in', '2m', '--ttl', '30s'], ['--in', '2m', '--ttl', '2d'],
                        ['--in', '2m', '--max-wakeups', '0'], ['--in', '2m', '--max-wakeups', '21'],
                        ['--script-type', 'py', '--in', '1m'], ['--in', '1m', '--json', '{"watch_meta":[]}']):
            with self.subTest(options=options), self.assertRaises(cli.ScheduleError):
                self.watch_request(*options, '--session-id', 's', '--prompt', 'p')

    def test_watch_receipt_and_list_filters(self):
        self.response['job'].update(root_run_id='chain', expires_at=1700014400)
        code, out, _ = self.run_cli('watch', '--in', '2m', '--session-id', 's', '--prompt', 'p')
        self.assertEqual(code, 0)
        for key in ('job_id', 'root_run_id', 'next_run_at', 'expires_at'):
            self.assertIn(key + '=', out)
        code, out, _ = self.run_cli('watch', '--in', '2m', '--session-id', 's', '--prompt', 'p', '--format', 'json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['job']['job_id'], JOB)
        valid = dict(self.response['job'])
        for key, value in (('job_id', 'bad'), ('next_run_at', None), ('next_run_at', True),
                           ('expires_at', float('inf')), ('expires_at', float('nan')), ('expires_at', False)):
            self.response = {'job': dict(valid, **{key: value})}
            with self.subTest(key=key, value=value):
                self.assertEqual(self.run_cli('watch', '--in', '2m', '--session-id', 's', '--prompt', 'p', '--format', 'json')[0], 1)
        self.response = {'job': {k: v for k, v in valid.items() if k != 'expires_at'}}
        self.assertEqual(self.run_cli('watch', '--in', '2m', '--session-id', 's', '--prompt', 'p')[0], 1)
        self.assertEqual(self.run_cli('list', '--job-kind', 'async_watch', '--root-run-id', 'chain')[0], 0)
        self.assertEqual(self.calls[-1][1], '/api/schedules?job_kind=async_watch&root_run_id=chain')

    def test_exit_zero_available_for_create_and_update(self):
        for command, options in (('create', []), ('update', [JOB])):
            args = cli.parser().parse_args([command, *options, '--condition', 'exit_zero'])
            self.assertEqual(cli.command_request(args)[2]['target_config']['condition'], 'exit_zero')


if __name__=='__main__':unittest.main()
