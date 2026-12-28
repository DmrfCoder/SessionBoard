"""Verify watch probes without contacting an external job or starting a host session."""

import io
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from tests.test_schedule_engine import FakeBoard
import unittest
from unittest.mock import Mock, patch

sys.path.insert(1, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import schedule_engine, schedule_store as store


class TransientProbeClassifierTests(unittest.TestCase):
    def test_transport_failures_and_deterministic_precedence(self):
        from tatai.core.watch_observer import is_transient_probe_error
        transient = ('Connection timed out', 'banner exchange: timeout', 'Connection reset',
                     'temporary failure in name resolution', 'TimeoutExpired', '托管脚本执行超时',
                     'HTTP 429', 'HTTP 502', 'HTTP 503', 'HTTP 504', 'could not resolve host',
                     'rate-limit reached')
        deterministic = ('SyntaxError', 'IndentationError', 'NameError', 'ImportError',
                         'ModuleNotFoundError', 'TypeError', 'ValueError', 'FileNotFoundError',
                         'PermissionError', 'Authentication failed', 'Ticket expired', 'Kerberos',
                         'command not found', 'TOWER_PROBE_ERROR')
        for text in transient:
            for field in ('stdout_tail', 'stderr_tail', 'error'):
                with self.subTest(text=text, field=field):
                    self.assertTrue(is_transient_probe_error(2, **{field: text}))
        for text in deterministic:
            with self.subTest(text=text):
                self.assertFalse(is_transient_probe_error(2, stderr_tail=text, error='HTTP 503'))
        self.assertFalse(is_transient_probe_error(2, error='unknown error'))
        self.assertFalse(is_transient_probe_error(0, stdout_tail='running'))


class ScheduleProbeTests(unittest.TestCase):
    def setUp(self):
        data = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(paths, 'DATA_DIR', Path(data)))
        self.notice = Mock(return_value='sent')
        board = FakeBoard()
        board.sessions['session-1'] = {'session_id': 'session-1', 'provider': 'codex', 'status': 'completed'}
        board.archived_sessions = {}
        board.feishu_service = lambda: SimpleNamespace(send_schedule_notice=self.notice)
        self.engine = schedule_engine.ScheduleEngine(board)
        self.addCleanup(self.engine.stop)
        self.session = self.enterContext(patch.object(self.engine, '_start_host', return_value=True))
        self.enterContext(patch.object(schedule_engine, 'bound_worktree', return_value=None))
        self.enterContext(patch.object(self.engine, '_queue_callback', side_effect=lambda entry, callback: callback(entry)))

    def payload(self, content, *, script_type='sh', condition='exit_zero', **fields):
        return {
            'name': '守望已有作业', 'job_kind': 'async_watch', 'target_kind': 'script_check',
            'target_config': {
                'script_type': script_type, 'script_content': content, 'condition': condition,
                'escalate_target': {'target_kind': 'session_followup',
                                    'target_config': {'session_id': 'session-1', 'prompt': '核对原作业'}},
            },
            **fields,
        }

    def check(self, job_id):
        run = store.create_manual_run(job_id)
        entry = schedule_engine._Execution(store.get_job(job_id), run)
        self.engine._execute(entry, False, False)
        return store.get_run(run['run_id'])

    def test_rejects_python_and_shell_syntax_at_registration_and_update(self):
        for script_type, content, message in (
            ('py', 'if True print("ready")\n', 'Python 脚本语法错误（第 1 行）'),
            ('sh', 'if true; then\n', 'Shell 脚本语法错误'),
        ):
            with self.subTest(script_type=script_type):
                with self.assertRaisesRegex(store.ScheduleValidationError, message):
                    store.create_job(self.payload(content, script_type=script_type))
                job = store.create_job(self.payload('exit 1' if script_type == 'sh' else 'raise SystemExit(1)',
                                                    script_type=script_type))
                with self.assertRaisesRegex(store.ScheduleValidationError, message):
                    store.update_job(job['job_id'], {'script_content': content})
                self.assertNotEqual(store.get_job(job['job_id'], include_script=True)['script_content'], content)

    def test_stderr_capture_needs_a_reader_only_for_python_watches(self):
        swallowed = (
            'import subprocess\n'
            'probe = subprocess.run(["ssh", "test.invalid", "python3 -c test"], capture_output=True, text=True)\n'
            'print(probe.stdout)\nraise SystemExit(probe.returncode)\n'
        )
        with self.assertRaisesRegex(store.ScheduleValidationError, '透传 stderr'):
            store.create_job(self.payload(swallowed, script_type='py'))
        for pipe in ('PIPE', 'subprocess.PIPE'):
            with self.subTest(pipe=pipe), self.assertRaisesRegex(store.ScheduleValidationError, '透传 stderr'):
                store.create_job(self.payload(
                    f'from subprocess import PIPE\nimport subprocess\nsubprocess.Popen(["true"], stderr={pipe})',
                    script_type='py',
                ))
        store.create_job(self.payload('import sys\n' + swallowed.replace(
            'print(probe.stdout)', 'print(probe.stdout)\nprint(probe.stderr, file=sys.stderr)',
        ), script_type='py'))
        store.create_job(self.payload(
            'from subprocess import Popen, PIPE\nimport sys\n'
            'out, err = Popen(["true"], stderr=PIPE).communicate()\nsys.stderr.buffer.write(err)',
            script_type='py',
        ))
        store.create_job(self.payload(swallowed, script_type='py', job_kind='schedule',
                                      schedule_kind='once', delay_seconds=30))

    def test_exit_zero_distinguishes_pending_from_probe_failure(self):
        for code, stdout, stderr, expected in (
            (0, '', '', 'triggered'),
            (1, '', '', 'succeeded'),
            (1, 'still running', 'benign progress', 'succeeded'),
            (2, '', '', 'failed'), (127, '', '', 'failed'), (255, '', '', 'failed'), (-15, '', '', 'failed'),
            (1, '', 'SyntaxError: invalid syntax', 'failed'),
            (1, '', 'ssh: Could not resolve hostname test.invalid', 'failed'),
            (1, '', 'kinit: Kerberos ticket expired', 'failed'),
            (1, 'TOWER_PROBE_ERROR\n' + 'x' * 9000, '', 'failed'),
        ):
            with self.subTest(code=code, stderr=stderr):
                result = schedule_engine._classify_script_outcome(
                    'async_watch', {'condition': 'exit_zero'},
                    code, io.BytesIO(stdout.encode()), io.BytesIO(stderr.encode()),
                )
                self.assertEqual(result['status'], expected)
                if expected == 'failed':
                    self.assertIn(f'退出码 {code}', result['error'])
        for script in ('exit 1', '[ -f ./missing ]'):
            fields = store.validate_job_payload(self.payload(script))
            self.assertEqual(schedule_engine.preflight_script_check(fields, script)['status'], 'succeeded')

    def test_regex_errors_respect_condition_and_ordinary_schedule_semantics(self):
        for kind, condition, code, stderr, expected in (
            ('async_watch', 'stdout_regex', 2, '', 'failed'),
            ('async_watch', 'output_regex', 1, 'Permission denied (publickey)', 'failed'),
            ('async_watch', 'output_regex', 5, '', 'succeeded'),
            ('async_watch', 'stderr_regex', 2, 'SyntaxError: ready', 'triggered'),
            ('async_watch', 'stderr_regex', -9, 'ready', 'failed'),
            ('async_watch', 'exit_nonzero', 255, '', 'triggered'),
            ('async_watch', 'exit_nonzero', 1, 'TOWER_PROBE_ERROR', 'failed'),
            ('schedule', 'stdout_regex', 2, 'SyntaxError: bad', 'succeeded'),
            ('schedule', 'exit_zero', 127, '', 'succeeded'),
        ):
            with self.subTest(kind=kind, condition=condition, code=code, stderr=stderr):
                result = schedule_engine._classify_script_outcome(
                    kind, {'condition': condition, 'pattern': 'ready'},
                    code, io.BytesIO(), io.BytesIO(stderr.encode()),
                )
                self.assertEqual(result['status'], expected)

    def test_observe_rejects_nonzero_empty_and_probe_diagnostics(self):
        for code, stdout, stderr, message in (
            (1, b'RUNNING', b'query unavailable', '退出码 1'),
            (0, b'', b'', '观测探针未输出状态内容'),
            (0, b'RUNNING', b'ssh: Connection refused', 'Connection refused'),
            (0, b'RUNNING', b'jq: parse error: bad JSON', 'parse error'),
            (0, b'TOWER_PROBE_ERROR\n' + b'x' * 9000, b'', '退出码 0'),
            (0, b'RUNNING', b'x' * 8188 + b'TOWER_PROBE_ERROR' + b'x' * 9000, '退出码 0'),
        ):
            with self.subTest(code=code, message=message):
                result = schedule_engine._classify_script_outcome(
                    'async_watch', {'condition': 'observe'}, code, io.BytesIO(stdout), io.BytesIO(stderr),
                )
                self.assertEqual(result['status'], 'failed')
                self.assertFalse(result['triggered_condition'])
                self.assertNotIn('observation', result)
                self.assertIn(message, result['error'])

    def test_observe_reads_full_small_json_and_bounds_large_output_to_tail(self):
        config = {'condition': 'observe'}
        full = b'{"state":"RUNNING","detail":"' + b'x' * 9000 + b'"}'
        large = b'x' * 65536 + b'\n{"state":"SUCCESSED"}\n'
        for stdout, state in ((full, 'running'), (large, 'successed')):
            result = schedule_engine._classify_script_outcome(
                'async_watch', config, 0, io.BytesIO(stdout), io.BytesIO(),
            )
            self.assertEqual(result['status'], 'observed')
            self.assertFalse(result['triggered_condition'])
            self.assertEqual(result['observation']['state_key'], state)
            self.assertTrue(result['observation']['structured'])
            self.assertLessEqual(len(result['stdout_tail']), 8192)

    def test_observe_rejects_shell_and_python_discard_at_registration_and_update(self):
        for script_type, invalid, valid in (
            ('sh', 'remote 2>/dev/null', 'echo RUNNING'),
            ('sh', 'out=$(remote 2>/dev/null || true); echo "$out"', 'echo RUNNING'),
            ('py', 'import subprocess\nsubprocess.run(["remote"], stderr=subprocess.DEVNULL)', 'print("RUNNING")'),
        ):
            options = {'condition': 'observe', 'script_type': script_type}
            with self.subTest(script_type=script_type, invalid=invalid):
                with self.assertRaisesRegex(store.ScheduleValidationError, 'stderr'):
                    store.create_job(self.payload(invalid, **options))
                job = store.create_job(self.payload(valid, **options))
                with self.assertRaisesRegex(store.ScheduleValidationError, 'stderr'):
                    store.update_job(job['job_id'], {'script_content': invalid})

    def test_preflight_timeout_reports_failure_without_a_run(self):
        script = 'while :; do :; done'
        result = schedule_engine.preflight_script_check(store.validate_job_payload(self.payload(script)), script,
                                                        timeout_cap=0.05)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('超时', result['error'])
        self.assertEqual(store.list_runs(), [])

    def test_third_failed_probe_pauses_and_wakes_once_then_resume_clears_state(self):
        job = store.create_job(self.payload('echo "SyntaxError: simulated remote failure" >&2; exit 1'))
        jid = job['job_id']
        for count in (1, 2):
            self.assertEqual(self.check(jid)['status'], 'failed')
            current = store.get_job(jid)
            self.assertEqual((current['status'], current['consecutive_failures']), ('active', count))
            self.session.assert_not_called()
        run = self.check(jid)
        paused = store.get_job(jid)
        self.assertEqual((run['status'], run['watch_trigger'], run['exit_code']), ('failed', 'probe_error', 1))
        self.assertEqual((paused['status'], paused['enabled'], paused['next_run_at']), ('paused_error', False, None))
        self.assertEqual((paused['consecutive_failures'], paused['wakeup_count']), (3, 1))
        self.assertEqual(paused['last_error'], run['error'])
        meta = paused['watch_meta']
        self.assertEqual((meta['check_count'], meta['paused_by'], meta['paused_reason'], meta['paused_by_user_at']),
                         (3, 'probe_error', run['error'], None))
        self.assertIn('退出码', meta['last_check_excerpt'])
        self.session.assert_called_once()
        prompt = self.session.call_args.args[4]
        for text in ('simulated remote failure', 'exit_code', 'stderr_tail', '严禁重复提交已有外部作业'):
            self.assertIn(text, prompt)
        with self.assertRaises(store.ScheduleValidationError):
            self.check(jid)
        resumed = store.resume_job(jid)
        self.assertEqual((resumed['status'], resumed['consecutive_failures'], resumed['last_error']), ('active', 0, None))
        self.assertNotIn('paused_by', resumed['watch_meta'])
        self.assertIsNone(resumed['watch_meta']['paused_reason'])

    def test_exhausted_budget_still_pauses_and_notifies(self):
        job = store.create_job(self.payload('exit 127', max_wakeups=1, max_consecutive_failures=1))
        sibling = store.create_job(self.payload('exit 1', root_run_id=job['root_run_id']))
        store.consume_watch_wakeup(sibling['job_id'])
        run = self.check(job['job_id'])
        current = store.get_job(job['job_id'])
        self.assertEqual((run['status'], run['watch_trigger']), ('failed', None))
        self.assertEqual((current['status'], current['enabled'], current['next_run_at']), ('paused_error', False, None))
        self.assertEqual((current['consecutive_failures'], current['wakeup_count']), (1, 0))
        self.assertIn('127', current['last_error'])
        self.assertEqual(current['watch_meta']['paused_by'], 'probe_error')
        self.session.assert_not_called()
        self.notice.assert_called_once()
        self.assertTrue(self.notice.call_args.kwargs['auto_paused'])

    def test_restart_settles_exhausted_probe_after_durable_pause(self):
        job = store.create_job(self.payload('exit 127', max_wakeups=1, max_consecutive_failures=1))
        sibling = store.create_job(self.payload('exit 1', root_run_id=job['root_run_id']))
        store.consume_watch_wakeup(sibling['job_id'])
        run = store.create_manual_run(job['job_id'])
        reason = '异步守望探针故障（退出码 127）'
        run = store.update_run(run['run_id'], exit_code=127, error=reason)
        self.assertIsNone(store.consume_watch_wakeup(
            job['job_id'], run_id=run['run_id'], trigger='probe_error',
            terminal_status='paused_error', final_error=reason,
        ))
        self.engine._execute(schedule_engine._Execution(job, run), True, False)
        self.assertEqual(store.get_run(run['run_id'])['status'], 'failed')
        self.assertEqual(store.get_job(job['job_id'])['status'], 'paused_error')
        self.session.assert_not_called()
        self.notice.assert_called_once()
        self.assertTrue(self.notice.call_args.kwargs['auto_paused'])

    def test_transient_probe_job_disappears_before_failure_threshold_is_read(self):
        job = store.create_job(self.payload('exit 1'))
        run = store.create_manual_run(job['job_id'])
        result = {'status': 'failed', 'exit_code': 2, 'stdout_tail': '', 'stderr_tail': 'HTTP 503',
                  'error': 'HTTP 503', 'triggered_condition': False}
        with patch.object(self.engine, '_run_script', return_value=result), \
             patch.object(self.engine, '_record_check', return_value=None), \
             patch.object(self.engine, '_finish') as finish:
            self.engine._script(schedule_engine._Execution(job, run))
        self.assertNotIn('effective_failure_threshold', finish.call_args.kwargs)
        self.assertEqual(finish.call_args.args[2], 'failed')

    def test_reserved_budget_probe_error_preserves_failure_count_and_single_notice(self):
        job = store.create_job(self.payload('exit 127', max_wakeups=1))
        sibling = store.create_job(self.payload('exit 1', root_run_id=job['root_run_id']))
        reserved_run = store.create_manual_run(sibling['job_id'])
        store.enqueue_watch_callback(sibling['job_id'], run_id=reserved_run['run_id'], trigger='ready',
                                     target_session_id='session-1', payload={})
        with store._connection(write=True) as conn:
            conn.execute('UPDATE schedule_jobs SET consecutive_failures=2 WHERE job_id=?', (job['job_id'],))
        run = self.check(job['job_id'])
        current = store.get_job(job['job_id'])
        self.assertEqual((run['status'], current['status'], current['consecutive_failures']),
                         ('failed', 'paused_error', 3))
        self.assertEqual(current['last_error'], run['error'])
        self.assertEqual(current['watch_meta']['paused_by'], 'probe_error')
        self.session.assert_not_called()
        self.notice.assert_called_once()
        self.assertTrue(self.notice.call_args.kwargs['auto_paused'])
        self.engine._execute(schedule_engine._Execution(current, run), True, False)
        self.assertEqual(store.get_job(job['job_id'])['consecutive_failures'], 3)
        self.notice.assert_called_once()
