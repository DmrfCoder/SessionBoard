"""Protocol, command safety, and dynamic-controller probe regressions."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import session_hosts
from tatai import paths
from tatai.core import probe_wait, team_orchestrator as orchestrator, teams
from tatai.core.board import Board
from tatai.web.handler import Handler
from tatai.web.handlers import worktree


SID = '9f073969-8d28-4a1d-8c03-e527f0d4c295'
PROBE = '<tower-probe label="等待远端任务" expect="nonempty">printf ready</tower-probe>'
MALFORMED_PROBE = PROBE.replace('nonempty', 'non-empty')
REJECTED_PROBE = '<tower-probe>touch written</tower-probe>'
FAST_LIMITS = {
    'PROBE_MIN_INTERVAL_SECS': 0.005, 'PROBE_DEFAULT_INTERVAL_SECS': 0.005,
    'PROBE_MIN_TIMEOUT_SECS': 0.07, 'PROBE_DEFAULT_TIMEOUT_SECS': 0.07,
    'PROBE_MIN_CMD_TIMEOUT_SECS': 0.025, 'PROBE_DEFAULT_CMD_TIMEOUT_SECS': 0.025,
}


class ProbeProtocolTests(unittest.TestCase):
    def test_probe_tag_trims_layout_without_masking_control_characters(self):
        directive = teams.parse_probe_directive('<tower-probe>\r\n  test -f state.json\n\t</tower-probe>')
        self.assertEqual(directive['command'], 'test -f state.json')
        directive = teams.parse_probe_directive('<tower-probe>\n\x0btest -f state.json\n</tower-probe>')
        self.assertIn('U+000B', probe_wait.validate_readonly_probe_command(directive['command'])[1])

    def test_limits_and_quoted_comparison(self):
        parsed = teams.parse_probe_directive(
            """<tower-probe interval="1" timeout='4000' cmd_timeout="inf" expect="change"
            label="待办 > 2 且 < 10" baseline="jobs < 8">printf ready</tower-probe>"""
        )
        self.assertEqual(parsed, {
            'command': 'printf ready', 'expect': 'change', 'label': '待办 > 2 且 < 10',
            'baseline': 'jobs < 8', 'interval': 5, 'timeout': 300, 'cmd_timeout': 20,
        })
        self.assertEqual(teams.parse_probe_directive(PROBE)['timeout'], 180)
        parsed = teams.parse_probe_directive('<tower-probe interval=900 timeout=-1 cmd_timeout=120>true</tower-probe>')
        self.assertEqual(tuple(parsed[k] for k in ('interval', 'timeout', 'cmd_timeout')), (300, 10, 60))

    def test_markdown_control_conflicts_and_display(self):
        for wrapped in (f'```html\n{PROBE}\n```', f'~~~~xml\n{PROBE}\n~~~~', f'`{PROBE}`', f'``{PROBE}``',
                        f'```html\n{PROBE}', f'> ```\n> {PROBE}\n> ```', f'- ```\n  {PROBE}\n  ```'):
            with self.subTest(wrapped=wrapped):
                self.assertIsNone(teams.parse_probe_directive(wrapped))
                self.assertEqual(teams.strip_probe_tags(wrapped), wrapped)
        for conflict in ('<tower-delegate to="ops" slice="a > b">检查</tower-delegate>',
                         "<tower-verdict status='PASS'>通过</tower-verdict>", PROBE):
            with self.subTest(conflict=conflict):
                self.assertIsNone(teams.parse_probe_directive(f'{PROBE}\n{conflict}'))
        self.assertIsNotNone(teams.parse_probe_directive(f'`<tower-verdict status="PASS">示例</tower-verdict>`\n{PROBE}'))
        self.assertEqual(teams.clean_display_reply(f'等待回执\n\n{PROBE}'), '等待回执')
        self.assertEqual(teams.clean_display_reply(f'`{PROBE}`\n\n{PROBE}'), f'`{PROBE}`')

    def test_readonly_commands(self):
        allowed = (
            "curl -fsS https://example.invalid/status | jq -e '.running < 3'",
            'printf "a > b" 2>/dev/null', 'printf ready >/dev/null', 'printf ready 2>&1',
            'printf ready &>/dev/null', 'printf ready > "/dev/null"', 'printf ready | wc -c',
            """printf '{"running":2}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["running"] < 3)'""",
            'wget -q -O - https://example.invalid/status', 'git rev-parse HEAD',
        )
        denied = (
            '', '\x00', 'echo ' + 'a' * 2000, 'rm gone', 'git push', 'git -C ../repo commit',
            'printf no > out.txt', 'cat < info', 'echo &> info', 'echo hello >>/dev/null',
            'curl -X POST https://example.invalid/status', 'curl --data a https://example.invalid/status',
            'curl -o out.txt https://example.invalid/status', 'curl file:///etc/hosts',
            "curl --write-out '%output{file}' https://example.invalid/status",
            'wget https://example.invalid/status', 'wget -O - --method=PUT https://example.invalid/status',
            """python3 -c 'open("file","w").write("bad")'""",
            """python3 -c 'import subprocess; subprocess.run(["pwd"])'""",
            "python3 -c 'import os; os.unlink(\"file\")'", 'echo ok | tee file',
            'sed -i foo file', 'perl -i file', 'brew install jq', 'npm install',
            'osascript script', 'open /tmp', 'echo ok; touch file', './curl http://localhost/',
            'echo $(rm gone)', 'rg --pre=script foo', 'git cat-file --filters HEAD:file',
        )
        for command in allowed:
            with self.subTest(command=command):
                self.assertEqual(probe_wait.validate_readonly_probe_command(command), (True, ''))
        for command in denied:
            with self.subTest(command=command):
                allowed, reason = probe_wait.validate_readonly_probe_command(command)
                self.assertFalse(allowed)
                self.assertTrue(reason)

    def test_python_probe_protects_builtin_names_and_attributes(self):
        allowed = 'import json as data; items = data.loads("[3, 1]"); print(sorted(items, key=int))'
        self.assertEqual(probe_wait.validate_readonly_probe_command(f'python3 -c {shlex.quote(allowed)}'), (True, ''))
        for script in (
            'min = eval; min("1")',
            'print = open',
            '[min("1") for min in [eval]]',
            '[min(1, 2) for min in [max]]',
            'sorted(["1"], key=eval)',
            'min(["json"], key=__import__)',
            'import json; json.loads("{}", object_hook=eval)',
            'import json as print',
            'import json as eval',
            'import json as _data',
            '_data = 1',
            'json = 1',
            'import sys; sys.exit = print',
        ):
            with self.subTest(script=script):
                self.assertFalse(probe_wait.validate_readonly_probe_command(f'python3 -c {shlex.quote(script)}')[0])

    def test_readonly_composition_continuations_and_quoted_newlines(self):
        for newline in ('\n', '\r\n'):
            command = f" \t [ -f state.json ] && \\{newline}\tcat state.json | jq -e '.done' || pgrep -f runner  \n"
            with self.subTest(newline=repr(newline)):
                rendered, stages = probe_wait._probe_shell(command)
                self.assertEqual(stages, [
                    ['[', '-f', 'state.json', ']'], ['cat', 'state.json'],
                    ['jq', '-e', '.done'], ['pgrep', '-f', 'runner'],
                ])
                self.assertEqual(rendered, "'[' -f state.json ']' && cat state.json | jq -e .done || pgrep -f runner")
        for delim in ("'", '"'):
            source = 'import json, sys\nif json.load(sys.stdin):\n    print(1)'
            command = f'cat state.json | python3 -c {delim}{source}{delim}'
            with self.subTest(delim=delim):
                rendered, stages = probe_wait._probe_shell(command)
                self.assertEqual(stages[-1], ['python3', '-c', source])
                self.assertEqual(shlex.split(rendered.rsplit(' | ', 1)[1]),
                                 [sys.executable, '-I', '-S', '-B', '-c', source])
        rendered, stages = probe_wait._probe_shell("printf 'literal && || ; $(...) `...\u0060\ntext'")
        self.assertEqual(shlex.split(rendered), stages[0])

    def test_diagnostics_identify_rejected_syntax_and_parameters(self):
        cases = (
            ('echo ' + 'x' * 2000, '2000 字符上限'),
            ('echo hi\x7f', 'U+007F'), ('printf ok\ncat state.json', '引号外裸换行'),
            ('echo ok\\\\\ncat state.json', '引号外裸换行'),
            ('echo ok; pwd', "';'"), ('echo ok & pwd', "'&'"),
            ('echo ok |& wc', "'|&'"), ('echo ok >> /dev/null', "'>>'"),
            ('cat < state.json', "'<'"), ('(pwd)', "'('"),
            ('echo "$(pwd)"', '$(...)'), ('echo `pwd`', '`...`'),
            ('echo $\\(pwd)', "')'"), ('printf "unfinished', '未闭合'),
            ('echo ok &&', "'&&' 后缺少"), ('|| pwd', "'||' 前缺少"),
            ('echo >&2', "'>&'"), ('echo > out.txt', '/dev/null'),
            ('true && touch flag', "'touch'"), ('true || rm flag', "'rm'"),
            ('true || git push', 'git push'), ('false && sort -oout.txt', '-oout.txt'),
            ('[ -f state.json', '独立的 ]'), ('pgrep -F file', "'-F'"),
            ('true || curl -X POST https://example.invalid/status', '-X'),
            ("true && python3 -c 'import os\nprint(1)'", '禁止导入 os'),
            ("python3 -c 'open(\"out\", \"w\")'", '禁止调用 open'),
            ("python3 -c 'import sys\nsys.stdout.write(\"x\")'", '属性 write'),
            ("python3 -c 'if True\n    print(1)'", '第 1 行语法错误'),
        )
        for command, expected in cases:
            with self.subTest(command=command[:120]):
                allowed, reason = probe_wait.validate_readonly_probe_command(command)
                self.assertFalse(allowed)
                self.assertIn(expected, reason)

    def test_uniq_probe_only_accepts_a_single_input_operand(self):
        for args in ('', '-c input.txt', '-cdi -f 2 -s3 input.txt', '-is2 -- -input',
                     '--count --repeated --unique --ignore-case --skip-fields=3 --skip-chars 1 input.txt',
                     '-u -'):
            with self.subTest(args=args):
                self.assertEqual(probe_wait.validate_readonly_probe_command(f'uniq {args}'), (True, ''))
        for command in ('uniq src.txt dst.txt', 'echo payload | uniq - ./target.txt',
                        'uniq -- - ./target.txt', 'uniq -f 2 src.txt dst.txt', 'uniq -s input.txt',
                        'uniq -z input.txt', 'uniq --skip-fields= input.txt', 'uniq --skip-chars -1 input.txt'):
            with self.subTest(command=command):
                self.assertFalse(probe_wait.validate_readonly_probe_command(command)[0])

    def test_worktree_lexical_and_resolved_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            main = directory / 'main repository'
            main.mkdir()
            isolated = directory / 'isolated'
            isolated.mkdir()
            (isolated / 'alias').symlink_to(main)
            self.assertFalse(probe_wait.validate_readonly_probe_command(
                f'cat "{main}/data.txt"', forbidden_root=main,
            )[0])
            self.assertTrue(probe_wait.validate_readonly_probe_command(
                f'cat "{main}-isolated/data.txt"', forbidden_root=main,
            )[0])
            for command in ('cat alias/data.txt', 'cat "../main repository/data.txt"',
                            'git -C .. -C "main repository" rev-parse HEAD',
                            'test -f isolated.txt && cat alias/data.txt',
                            'true || git -C .. -C "main repository" rev-parse HEAD'):
                with self.subTest(command=command):
                    self.assertFalse(probe_wait.validate_readonly_probe_command(
                        command, forbidden_root=main, cwd=isolated,
                    )[0])
            runner = Mock()
            result = probe_wait.run_probe_wait(
                'cat alias/data.txt', cwd=isolated, forbidden_root=main, command_runner=runner,
            )
            self.assertEqual(result['status'], 'rejected')
            result = probe_wait.run_probe_wait(
                'git -C .. -C "main repository" rev-parse HEAD',
                cwd=isolated, forbidden_root=main, command_runner=runner,
            )
            self.assertEqual(result['status'], 'rejected')
            runner.assert_not_called()


class ProbeRunnerTests(unittest.TestCase):
    def setUp(self):
        limits = patch.multiple(probe_wait, **FAST_LIMITS)
        limits.start()
        self.addCleanup(limits.stop)

    def run_with_samples(self, samples, **options):
        samples = iter(samples)
        last = None

        def runner(*_, **__):
            nonlocal last
            last = next(samples, last)
            return subprocess.CompletedProcess(args=[], returncode=last[0], stdout=last[1])

        return probe_wait.run_probe_wait('printf ready', cwd='', command_runner=runner, **options)

    def test_exit0_and_nonempty_matching(self):
        result = self.run_with_samples([(1, 'no'), (0, '')], expect='exit0')
        self.assertEqual((result['status'], result['ticks'], result['observed_change']), ('matched', 2, True))
        result = self.run_with_samples([(0, '  '), (1, 'text'), (0, ' ready ')], expect='nonempty')
        self.assertEqual((result['status'], result['ticks']), ('matched', 3))

    def test_change_uses_initial_or_explicit_baseline(self):
        callback = Mock()
        result = self.run_with_samples([(0, 'running  1'), (0, 'running 1\n'), (1, 'running 1')],
                                       expect='change', on_tick=callback)
        self.assertEqual((result['status'], result['ticks'], result['observed_change']), ('changed', 3, True))
        self.assertEqual([args[0]['ticks'] for args, _ in callback.call_args_list], [1, 2, 3])
        self.assertTrue({'label', 'expect', 'ticks', 'interval', 'timeout', 'elapsed_secs', 'started_at'}
                        <= callback.call_args.args[0].keys())
        result = self.run_with_samples([(0, 'step 2')], expect='change', baseline='step 1')
        self.assertEqual((result['status'], result['ticks'], result['observed_change']), ('changed', 1, False))
        result = self.run_with_samples([(0, ''), (0, 'ready')], expect='change', baseline='')
        self.assertEqual((result['status'], result['ticks']), ('changed', 2))

    def test_timeout_distinguishes_progress_and_truncates_output(self):
        for samples, expected in (
            ([(1, 'pending')], False),
            ([(1, 'x' * 1500 + '1'), (1, 'x' * 1500 + '2')], True),
            ([(1, 'pending'), (2, 'pending')], True),
        ):
            with self.subTest(expected=expected, length=len(samples[0][1])):
                result = self.run_with_samples(samples)
                self.assertEqual((result['status'], result['observed_change']), ('timeout', expected))
                self.assertLessEqual(len(result['stdout']), 1500)

    def test_command_timeout_cleans_full_group_before_polling(self):
        process = Mock(pid=43210, returncode=-signal.SIGKILL)
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock()
        process.wait.side_effect = [subprocess.TimeoutExpired('probe', 0.15), -signal.SIGKILL]
        selector = Mock()
        selector.__enter__ = Mock(return_value=selector)
        selector.__exit__ = Mock()
        selector.select.return_value = []
        with patch.object(probe_wait.subprocess, 'Popen', return_value=process) as launch, \
                patch.object(probe_wait.selectors, 'DefaultSelector', return_value=selector), \
                patch.object(probe_wait.os, 'killpg') as kill, \
                patch.object(probe_wait.time, 'monotonic', side_effect=[0, 1, 3]):
            result = probe_wait._run_command('printf ready | wc -c', cwd='/probe', timeout=2,
                                             should_interrupt=lambda: None)
        self.assertTrue(result['command_timed_out'])
        self.assertEqual(kill.call_args_list, [call(43210, signal.SIGTERM), call(43210, signal.SIGKILL)])
        self.assertEqual(process.wait.call_count, 2)
        self.assertTrue(launch.call_args.kwargs['start_new_session'])
        self.assertEqual(launch.call_args.kwargs['stdin'], subprocess.DEVNULL)
        runner = Mock(side_effect=[subprocess.TimeoutExpired('probe', 0.025), subprocess.CompletedProcess([], 0)])
        result = probe_wait.run_probe_wait('printf ready', cwd='', command_runner=runner)
        self.assertEqual((result['status'], result['ticks'], result['observed_change']), ('matched', 2, False))

    def test_stop_process_group_ignores_eperm_and_only_signals_a_live_leader(self):
        for first_poll in (0, None):
            with self.subTest(first_poll=first_poll):
                process = Mock(pid=43210)
                process.poll.side_effect = [first_poll, -signal.SIGTERM]
                denied = PermissionError(1, 'Operation not permitted')
                with patch.object(probe_wait.os, 'killpg', side_effect=denied) as kill_group, \
                        patch.object(probe_wait.os, 'kill') as kill_pid:
                    probe_wait._stop_process_group(process)
                self.assertEqual(kill_group.call_args_list,
                                 [call(process.pid, signal.SIGTERM), call(process.pid, signal.SIGKILL)])
                self.assertEqual(process.wait.call_args_list,
                                 [call(timeout=probe_wait._TERMINATE_GRACE_SECS), call()])
                if first_poll is None:
                    kill_pid.assert_called_once_with(process.pid, signal.SIGTERM)
                else:
                    kill_pid.assert_not_called()

    def test_cancellation_during_interval_and_during_command(self):
        for method, status in (('stop', 'stopped'), ('callback', 'interrupted'), ('wake', 'interrupted')):
            with self.subTest(method=method):
                ready, interrupt = threading.Event(), threading.Event()
                options = {'stop': {'stop_event': interrupt}, 'callback': {'has_interrupt': interrupt.is_set},
                           'wake': {'wakeup_event': interrupt}}[method]
                output = {}

                def target():
                    output.update(probe_wait.run_probe_wait(
                        'printf pending', cwd='', interval=5, timeout=10,
                        command_runner=lambda *_, **__: subprocess.CompletedProcess([], 1, 'pending'),
                        on_tick=lambda _: ready.set(), **options,
                    ))

                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                try:
                    self.assertTrue(ready.wait(2))
                    interrupt.set()
                    thread.join(0.75)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual((output['status'], output['ticks'], output['stdout']), (status, 1, 'pending'))
                finally:
                    interrupt.set()
                    thread.join(1)
        event = threading.Event()
        process = Mock(pid=43210, returncode=-signal.SIGTERM)
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock()
        selector = Mock()
        selector.__enter__ = Mock(return_value=selector)
        selector.__exit__ = Mock()

        def interrupted_select(*_):
            event.set()
            return []

        selector.select.side_effect = interrupted_select
        with patch.object(probe_wait.subprocess, 'Popen', return_value=process), \
                patch.object(probe_wait.selectors, 'DefaultSelector', return_value=selector), \
                patch.object(probe_wait.os, 'killpg') as kill:
            result = probe_wait.run_probe_wait('printf ready', cwd='', has_interrupt=event.is_set, cmd_timeout=2)
        self.assertEqual(result['status'], 'interrupted')
        self.assertEqual(kill.call_args_list, [call(43210, signal.SIGTERM), call(43210, signal.SIGKILL)])

    def test_real_readonly_pipeline(self):
        with tempfile.TemporaryDirectory() as cwd:
            result = probe_wait.run_probe_wait(
                "printf '  x > y  ' | tr 'x' 'z' 2>/dev/null", cwd=cwd, expect='nonempty',
                timeout=5, cmd_timeout=2,
            )
        self.assertEqual((result['status'], result['stdout']), ('matched', '  z > y  '))


class DynamicProbeTests(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        data = Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        cwd = data / 'workspace'
        cwd.mkdir()
        ctx.enter_context(patch.multiple(
            paths, DATA_DIR=data, CREATED_THREADS_FILE=data / 'created-threads.json',
            ARCHIVED_FILE=data / 'archived.json', READ_MARKERS_FILE=data / 'read-markers.json',
            FOLLOWUP_REQUESTS_FILE=data / 'followup-requests.json',
        ))
        ctx.enter_context(patch.multiple(session_hosts, DATA_DIR=data, DB=data / 'session-hosts.sqlite3'))
        self.board = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        ctx.enter_context(patch.object(orchestrator, '_dispatch_next_team_followup'))
        ctx.enter_context(patch.object(worktree, 'dispatch_ready_worktree_auto_merges'))
        self.abort_worker = ctx.enter_context(patch.object(orchestrator, '_abort_single_worker', return_value=False))
        self.board.sessions[SID] = {
            'session_id': SID, 'provider': 'codex', 'status': 'completed', 'is_team_root': True, 'cwd': str(cwd),
        }
        self.cfg = teams.daily_dev_preset()
        self.cfg['final_gate']['enabled'] = False
        self.cfg['max_hops'] = 6
        self.cfg['max_role_cycles'] = 3
        self.addCleanup(self.finish_turn)

    def finish_turn(self):
        if orchestrator.is_team_run_active(SID):
            orchestrator.interrupt_team_session(self.board, SID)
            self.wait_for(lambda: not orchestrator.is_team_run_active(SID))

    def wait_for(self, condition):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if value := condition():
                return value
            threading.Event().wait(0.01)
        self.fail('动态探针测试等待超时')

    def start(self, executor, prompt='执行现有任务'):
        teams.enable_team_session(SID, self.cfg)
        orchestrator.start_team_turn(self.board, SID, prompt=prompt, worker_executor=executor)

    def settled(self, outcome='completed'):
        self.wait_for(lambda: not orchestrator.is_team_run_active(SID))
        state = teams.get_team_session(SID)['state']
        self.assertEqual(state['last_turn_outcome'], outcome, state.get('last_error'))
        self.assertIsNone(state['active_probe'])
        self.assertIsNone(state['phase_label'])
        return state

    def ledger(self, kind):
        return [entry for entry in teams.list_ledger_entries(SID) if entry['meta'].get('kind') == kind]

    def test_protocol_prompt_only_for_dynamic_delegating_controller(self):
        roles = {role['id']: role for role in self.cfg['roles']}
        cases = (
            (self.cfg, roles['lead'], {'is_coordinator': True, 'allow_delegation': True}, True),
            (self.cfg, roles['lead'], {'is_coordinator': True, 'allow_delegation': False}, False),
            (self.cfg, roles['lead'], {'is_coordinator': True, 'allow_delegation': True, 'allow_probe': False}, False),
            (self.cfg, roles['lead'], {'is_coordinator': True, 'allow_delegation': True, 'expect_verdict': True}, False),
            (self.cfg, roles['ops'], {'allow_delegation': True}, False),
            (dict(self.cfg, mode='pipeline'), roles['lead'], {'is_coordinator': True, 'allow_delegation': True}, False),
        )
        for config, role, options, expected in cases:
            with self.subTest(role=role['id'], mode=config['mode'], options=options):
                prompt, _ = teams.build_worker_prompt_with_delta(SID, config, role, '验证', **options)
                self.assertEqual('<tower-probe' in prompt, expected)
                if expected:
                    self.assertIn("test -f state.json && jq -e '.done' state.json", prompt)
                    self.assertIn('禁用 ;、$(...)、写操作和 Worktree 主仓路径', prompt)

    def test_match_resumes_without_probe_time_tokens_or_hops(self):
        instructions, frames = [], []
        stage_clock = [10.0]

        def executor(_role, _prompt, instruction):
            instructions.append(instruction)
            frames.append(teams.get_team_session(SID)['state']['inflight_checkpoint'])
            return ('正在等状态。' + PROBE if len(instructions) == 1 else '已收到结果，结束。', SID)

        def run(**options):
            state = teams.public_session_info(SID)
            self.assertEqual(state['active_probe']['ticks'], 0)
            self.assertIn('等待远端任务', state['phase_label'])
            inflight = teams.get_team_session(SID)['state']['inflight_checkpoint']
            self.assertIn('服务重启', inflight['pending_instruction'])
            self.assertEqual(inflight['dynamic_resume_role_id'], 'lead')
            self.assertEqual(inflight['stage_exec_secs'], frames[0]['stage_exec_secs'])
            stage_clock[0] += 120.0
            return {'status': 'matched', 'stdout': 'ready', 'returncode': 0, 'ticks': 2, 'elapsed_secs': 120}

        fake_time = Mock(wraps=time)
        fake_time.monotonic.side_effect = lambda: stage_clock[0]
        with patch.object(orchestrator, 'time', fake_time), patch.object(probe_wait, 'run_probe_wait', side_effect=run) as probe:
            self.start(executor)
            state = self.settled()
        probe.assert_called_once()
        self.assertEqual((state['hop_count'], state['budget_hop_count']), (0, 0))
        self.assertEqual((frames[1]['stage_exec_secs'], frames[1]['stage_uncached_tokens']), (0, 0))
        self.assertIn('ready', instructions[1])
        self.assertEqual(self.ledger('probe_wait_done')[0]['meta']['status'], 'matched')
        replies = [e for e in teams.list_ledger_entries(SID) if e['entry_kind'] == 'role_reply']
        self.assertTrue(replies[0]['meta']['is_intermediate'])
        self.assertEqual(replies[0]['meta']['probe_wait']['label'], '等待远端任务')
        self.assertFalse(replies[-1]['meta']['is_intermediate'])

    def test_first_progress_reply_is_visible_with_probe_and_internal_retry_is_folded(self):
        lead = next(role for role in self.cfg['roles'] if role['id'] == 'lead')
        lead['mention'] = '3-1'
        prompt = '@3-1 任务进展如何了，为啥这么久了还没收敛'
        progress = '首批已完成，剩余样本正在复核。'
        retry = '已改用有效的只读查询。'
        final = '剩余样本已复核。'
        cases = (
            (f'{progress}\n{PROBE}', False, False),
            (f'{progress}\n{MALFORMED_PROBE}', False, True),
            (f'{progress}\n{REJECTED_PROBE}', False, True),
            (PROBE, True, False),
        )
        for first_reply, first_intermediate, rejected in cases:
            with self.subTest(first_reply=first_reply):
                output = [first_reply, *([f'{retry}\n{PROBE}'] if rejected else []), final]
                executor = Mock(side_effect=[(reply, SID) for reply in output])
                with patch.object(probe_wait, 'run_probe_wait', return_value={'status': 'matched'}) as probe:
                    self.start(executor, prompt)
                    state = self.settled()
                probe.assert_called_once()
                entries = teams.list_ledger_entries(SID, after_seq=state['turn_start_seq'])
                replies = [entry for entry in entries if entry['entry_kind'] == 'role_reply']
                self.assertEqual([entry['text'] for entry in replies], output)
                self.assertEqual([entry['meta']['is_intermediate'] for entry in replies],
                                 [first_intermediate, *([True] if rejected else []), False])
                self.assertFalse(replies[0]['meta'].get('is_mid_turn_reply'))
                self.assertEqual(sum(entry['meta'].get('kind') == 'probe_wait_rejected' for entry in entries), int(rejected))
                if rejected:
                    self.assertIn('探针已退回', executor.call_args_list[1].args[2])

    def test_invalid_command_is_rejected_and_sent_back(self):
        instructions = []

        def executor(_role, _prompt, instruction):
            instructions.append(instruction)
            return ('<tower-probe>touch written</tower-probe>' if len(instructions) == 1 else '已改用状态回报。', SID)

        with patch.object(probe_wait, 'run_probe_wait') as probe:
            self.start(executor)
            state = self.settled()
        probe.assert_not_called()
        self.assertIn('只读查询', instructions[1])
        self.assertIn("'touch'", instructions[1])
        self.assertIn("test -f state.json && jq -e '.done' state.json", instructions[1])
        self.assertEqual(len(self.ledger('probe_wait_rejected')), 1)
        self.assertEqual((state['hop_count'], state['budget_hop_count']), (0, 0))

    def test_malformed_probes_retry_without_committing_a_terminal_reply(self):
        for reply in (PROBE.replace('nonempty', 'non-empty'), f'{PROBE}\n{PROBE}',
                      '<tower-probe expect="exit0">printf ready', '等待结果\n<tower-probe'):
            with self.subTest(reply=reply):
                instructions = []
                checkpoints = []

                def executor(_role, _prompt, instruction):
                    instructions.append(instruction)
                    checkpoints.append(teams.get_team_session(SID)['state']['inflight_checkpoint'])
                    return (f'准备轮询\n{reply}' if len(instructions) == 1 else '已改用状态回报。', SID)

                before = len(self.ledger('probe_wait_rejected'))
                with patch.object(probe_wait, 'run_probe_wait') as probe:
                    self.start(executor)
                    state = self.settled()
                probe.assert_not_called()
                self.assertEqual(len(instructions), 2)
                self.assertIn('探针格式无效', instructions[1])
                self.assertEqual(checkpoints[1]['pending_instruction'], instructions[1])
                self.assertTrue(checkpoints[1]['pending_coordinator_summary'])
                rejections = self.ledger('probe_wait_rejected')[before:]
                self.assertEqual([entry['meta']['label'] for entry in rejections], ['格式无效'])
                replies = [entry for entry in teams.list_ledger_entries(SID, after_seq=state['turn_start_seq'])
                           if entry['entry_kind'] == 'role_reply']
                self.assertEqual([entry['meta']['is_intermediate'] for entry in replies], [True, False])

    def test_two_rejections_disable_probe_and_ordinary_reply_recovers(self):
        for reply in ('常规只读检查已完成。', PROBE + '\n常规只读检查已完成。',
                      '常规只读检查已完成。\n<tower-probe>printf ready'):
            with self.subTest(reply=reply):
                checkpoints = []
                instructions = []

                def executor(_role, _prompt, instruction):
                    instructions.append(instruction)
                    checkpoints.append(teams.get_team_session(SID)['state']['inflight_checkpoint'])
                    replies = ('<tower-probe>printf ok; pwd</tower-probe>',
                               '<tower-probe>touch out.txt</tower-probe>', reply)
                    return replies[len(instructions) - 1], SID

                before = len(self.ledger('probe_wait_rejected'))
                with patch.object(probe_wait, 'run_probe_wait') as probe, \
                        patch.object(teams, 'build_worker_prompt_with_delta', wraps=teams.build_worker_prompt_with_delta) as build:
                    self.start(executor)
                    state = self.settled()
                probe.assert_not_called()
                self.assertEqual([call.kwargs['allow_probe'] for call in build.call_args_list], [True, True, False])
                self.assertIn("';'", instructions[1])
                self.assertIn("'touch'", instructions[2])
                self.assertIn('本步已禁用 <tower-probe>', instructions[2])
                self.assertIn('常规只读手段', instructions[2])
                self.assertEqual(checkpoints[-1]['dynamic_probe_rejections'], 2)
                self.assertEqual(len(self.ledger('probe_wait_rejected')[before:]), 2)
                replies = [entry for entry in teams.list_ledger_entries(SID, after_seq=state['turn_start_seq'])
                           if entry['entry_kind'] == 'role_reply']
                self.assertEqual(replies[-1]['text'], '常规只读检查已完成。')
                self.assertFalse(replies[-1]['meta']['is_intermediate'])

    def test_consecutive_probe_only_output_stops_after_disabled_recovery_step(self):
        for last_reply in (PROBE, '<tower-probe expect="changed">printf ready</tower-probe>',
                           '<tower-probe>printf ready'):
            with self.subTest(last_reply=last_reply):
                invalid = '<tower-probe expect="changed">printf ready</tower-probe>'
                executor = Mock(side_effect=[(invalid, SID), (invalid, SID), (last_reply, SID)])
                before = len(self.ledger('probe_wait_rejected'))
                with patch.object(probe_wait, 'run_probe_wait') as probe:
                    self.start(executor)
                    state = self.settled('failed')
                probe.assert_not_called()
                self.assertEqual(executor.call_count, 3)
                self.assertEqual(len(self.ledger('probe_wait_rejected')[before:]), 3)
                self.assertIn('禁用后仍未提供有效回复', state['last_error'])

    def test_unclosed_probe_examples_in_markdown_can_finish_the_turn(self):
        def executor(*_):
            return '结单说明。\n\n示例 `<tower-probe`\n\n```html\n<tower-probe>\n```', SID

        with patch.object(probe_wait, 'run_probe_wait') as probe:
            self.start(executor)
            self.settled()
        probe.assert_not_called()
        self.assertEqual(self.ledger('probe_wait_rejected'), [])

    def test_bound_main_checkout_uses_worktree_cwd_and_rejects_main_paths(self):
        forbidden = Path(self.board.sessions[SID]['cwd'])
        isolated = forbidden.parent / 'isolated'
        isolated.mkdir()
        (isolated / 'alias').symlink_to(forbidden)
        checkout = {'session_id': SID, 'repo_root': str(forbidden), 'worktree_path': str(isolated),
                    'managed_by_tower': True}
        instructions = []
        commands = ['cat ./status', f'cat "{forbidden}/status"', 'cat ./status', 'cat alias/status']

        def executor(_role, _prompt, instruction):
            instructions.append(instruction)
            if len(instructions) <= len(commands):
                return f'<tower-probe>{commands[len(instructions) - 1]}</tower-probe>', SID
            return '已放弃探针。', SID

        with patch.object(worktree, 'bound_worktree', side_effect=lambda *_, **kwargs: (
            None if kwargs.get('include_inactive') else checkout
        )), patch.object(probe_wait, 'run_probe_wait', return_value={'status': 'matched'}) as probe:
            self.start(executor)
            self.settled()
        self.assertEqual([(item.kwargs['command'], item.kwargs['cwd'], item.kwargs['forbidden_root'])
                          for item in probe.call_args_list], [('cat ./status', str(isolated), str(forbidden))] * 2)
        self.assertEqual(len(self.ledger('probe_wait_start')), 2)
        self.assertEqual(len(self.ledger('probe_wait_rejected')), 2)
        for index in (2, 4):
            self.assertIn('Worktree 主仓路径', instructions[index])

    def test_unmanaged_or_same_real_checkout_keeps_session_cwd(self):
        cwd = Path(self.board.sessions[SID]['cwd'])
        alias = cwd.with_name('workspace-alias')
        alias.symlink_to(cwd)
        cases = [(cwd.with_name('external'), False), (alias, True), ('', True)]
        if sys.platform == 'darwin':
            cases.append((cwd.with_name(cwd.name.upper()), True))
        for worktree_path, managed in cases:
            checkout = {'session_id': SID, 'repo_root': str(cwd), 'worktree_path': str(worktree_path),
                        'managed_by_tower': managed}
            with self.subTest(checkout=checkout):
                executor = Mock(side_effect=[(f'<tower-probe>cat "{cwd}/status"</tower-probe>', SID), ('已完成。', SID)])
                with patch.object(worktree, 'bound_worktree', side_effect=lambda *_, **kwargs: (
                    None if kwargs.get('include_inactive') else checkout
                )), patch.object(probe_wait, 'run_probe_wait', return_value={'status': 'matched'}) as probe:
                    self.start(executor)
                    self.settled()
                probe.assert_called_once()
                self.assertEqual((probe.call_args.kwargs['cwd'], probe.call_args.kwargs['forbidden_root']),
                                 (str(cwd), ''))
                self.assertEqual(self.ledger('probe_wait_rejected'), [])

    def test_stagnant_probes_trigger_external_wait_guard(self):
        def executor(*_):
            return PROBE, SID

        with patch.object(probe_wait, 'run_probe_wait', return_value={
            'status': 'timeout', 'observed_change': False, 'ticks': 4, 'elapsed_secs': 600,
        }) as probe:
            self.start(executor)
            state = self.settled('paused_checkpoint')
        self.assertEqual(probe.call_count, 3)
        cp = state['checkpoint']
        self.assertEqual((cp['kind'], cp['stall_kind'], cp['stall_count']),
                         ('convergence_guard', 'external_wait_stall', 3))
        self.assertEqual((cp['dynamic_hops'], cp['dynamic_budget_hops']), (0, 3))
        self.assertEqual([e['outcome'] for e in cp['stall_trace']], ['wait_stall'] * 3)
        self.assertTrue(cp['pending_coordinator_summary'])

    def test_progressing_timeout_resets_probe_stagnation(self):
        tracker = orchestrator._ConvergenceTracker(3)
        lead = next(role for role in self.cfg['roles'] if role['id'] == 'lead')
        self.assertTrue(tracker.observe_probe(lead, {'status': 'timeout'}))
        self.assertFalse(tracker.observe_probe(lead, {'status': 'timeout', 'observed_change': True}))
        self.assertEqual(tracker.role_stall_counts['lead'], 0)
        self.assertEqual(tracker.role_wait_stall_counts['lead'], 0)
        self.assertEqual([step['outcome'] for step in tracker.role_traces['lead']], ['wait_stall', 'waiting'])

    def test_mid_turn_followup_interrupts_and_passes_last_snapshot_to_controller(self):
        instructions = []

        def executor(_role, _prompt, instruction):
            instructions.append(instruction)
            return (PROBE if len(instructions) == 1 else '已回应中途追问。', SID)

        real_run = probe_wait.run_probe_wait

        def run(**options):
            return real_run(
                **options, command_runner=lambda *_, **__: subprocess.CompletedProcess([], 1, 'running 42'),
            )

        with patch.object(probe_wait, 'run_probe_wait', side_effect=run):
            self.start(executor)
            self.wait_for(lambda: (teams.public_session_info(SID)['active_probe'] or {}).get('ticks') == 1)
            self.assertTrue(orchestrator.team_mid_turn_capability(self.board, SID))
            sent_at = time.monotonic()
            result = orchestrator.send_team_mid_turn_followup(
                self.board, SID, {'request_id': 'probe-followup', 'prompt': '现在进度是多少？'},
            )
            state = self.settled()
            self.assertLess(time.monotonic() - sent_at, 4)
        self.assertEqual(result['mode'], 'wake_coordinator')
        self.assertIn('现在进度是多少？', instructions[1])
        self.assertIn('running 42', instructions[1])
        self.assertEqual(self.ledger('probe_wait_done')[0]['meta']['status'], 'interrupted')
        self.assertEqual((state['hop_count'], state['budget_hop_count']), (0, 0))

    def test_progress_followup_during_probe_publishes_reply_and_resumes_goal(self):
        self.cfg['final_gate']['enabled'] = True
        draft = 'Phase 1 已完成，Phase 2 正在运行中。'
        final = '任务已全部完成并验收通过。'
        resumed = threading.Event()
        allow_completion = threading.Event()
        self.addCleanup(allow_completion.set)

        def executor(_role, _prompt, instruction):
            if instruction == '执行现有任务':
                return PROBE, SID
            if '用户最新中途追问' in instruction:
                self.assertIn('任务跑完了吗', instruction)
                return draft, SID
            self.assertIn('阶段进度回复已展示给用户', instruction)
            resumed.set()
            if not allow_completion.wait(5):
                raise RuntimeError('测试没有释放续跑后的最终结单')
            return final, SID

        real_run = probe_wait.run_probe_wait

        def run(**options):
            return real_run(
                **options, command_runner=lambda *_, **__: subprocess.CompletedProcess([], 1, 'running 42'),
            )

        with (
            patch.object(probe_wait, 'run_probe_wait', side_effect=run),
            patch.object(orchestrator, '_audit_closing_reply', return_value={'gate_verdict': 'PASS'}) as audit,
        ):
            self.start(executor)
            self.wait_for(lambda: (teams.public_session_info(SID)['active_probe'] or {}).get('ticks') == 1)
            sent = orchestrator.send_team_mid_turn_followup(
                self.board, SID, {'request_id': 'probe-progress', 'prompt': '任务跑完了吗'},
            )
            self.assertEqual(sent['mode'], 'wake_coordinator')
            self.assertTrue(resumed.wait(5))
            entry, = [entry for entry in teams.list_ledger_entries(SID) if entry['meta'].get('is_mid_turn_reply')]
            self.assertEqual(entry['text'], draft)
            self.assertFalse(entry['meta']['is_intermediate'])
            self.assertTrue(orchestrator.is_team_run_active(SID))
            audit.assert_not_called()
            allow_completion.set()
            state = self.settled()
            audit.assert_called_once()
            self.assertEqual(audit.call_args.args[4]['clean_reply'], final)
        self.assertEqual(self.ledger('probe_wait_done')[0]['meta']['status'], 'interrupted')
        self.assertEqual((state['hop_count'], state['budget_hop_count']), (0, 0))

    def test_progress_followup_during_probe_is_visible_when_attaching_another_probe(self):
        progress = '已核对首批结果，剩余样本还有两组。'
        retry = '已修正查询。'
        final = '剩余样本已复核。'

        def run_probe(*, wakeup_event, **_options):
            if probe.call_count == 1:
                self.assertTrue(wakeup_event.wait(5))
                return {'status': 'interrupted'}
            return {'status': 'matched'}

        for followup_probe in (PROBE, MALFORMED_PROBE, REJECTED_PROBE):
            with self.subTest(followup_probe=followup_probe):
                rejected = followup_probe != PROBE
                output = [PROBE, f'{progress}\n{followup_probe}', *([f'{retry}\n{PROBE}'] if rejected else []), final]
                executor = Mock(side_effect=[(reply, SID) for reply in output])
                with patch.object(probe_wait, 'run_probe_wait', side_effect=run_probe) as probe:
                    self.start(executor)
                    self.wait_for(lambda: teams.public_session_info(SID)['active_probe'])
                    sent = orchestrator.send_team_mid_turn_followup(
                        self.board, SID, {'request_id': 'probe-progress', 'prompt': '任务跑完了吗'},
                    )
                    self.assertEqual(sent['mode'], 'wake_coordinator')
                    state = self.settled()
                self.assertEqual(probe.call_count, 2)
                entries = teams.list_ledger_entries(SID, after_seq=state['turn_start_seq'])
                replies = [entry for entry in entries if entry['entry_kind'] == 'role_reply']
                self.assertEqual([entry['text'] for entry in replies], output)
                self.assertEqual([entry['meta']['is_intermediate'] for entry in replies],
                                 [True, False, *([True] if rejected else []), False])
                self.assertEqual([entry for entry in replies if entry['meta'].get('is_mid_turn_reply')], [replies[1]])
                self.assertEqual([entry['meta']['status'] for entry in entries if entry['meta'].get('kind') == 'probe_wait_done'],
                                 ['interrupted', 'matched'])
                if rejected:
                    self.assertIn('探针已退回', executor.call_args_list[2].args[2])

    def test_stop_clears_active_probe_and_leaves_no_coordinator_followup(self):
        worker = Mock(return_value=(PROBE, SID))
        real_run = probe_wait.run_probe_wait

        def run(**options):
            return real_run(
                **options, command_runner=lambda *_, **__: subprocess.CompletedProcess([], 1, 'running'),
            )

        with patch.object(probe_wait, 'run_probe_wait', side_effect=run):
            self.start(worker)
            self.wait_for(lambda: (teams.public_session_info(SID)['active_probe'] or {}).get('ticks') == 1)
            orchestrator.interrupt_team_session(self.board, SID)
            state = self.settled('stopped')
        worker.assert_called_once()
        self.abort_worker.assert_not_called()
        self.assertIsNone(state['inflight_checkpoint'])
        self.assertEqual(self.ledger('probe_wait_done')[0]['meta']['status'], 'stopped')

    def test_restart_keeps_controller_checkpoint_for_long_probe(self):
        teams.enable_team_session(SID, self.cfg)
        now = time.time()
        teams.update_team_state(
            SID, status='running', phase_label='等待远端任务',
            active_probe={'label': '等待远端任务', 'ticks': 26, 'started_at': now - 2000},
            inflight_checkpoint={
                'dynamic_resume_role_id': 'lead', 'dynamic_hops': 0, 'dynamic_budget_hops': 0,
                'pending_instruction': '重新核对远端任务', 'pending_coordinator_summary': True,
                'updated_at': now - 2000,
            },
        )
        with patch.object(orchestrator, '_ensure_native_resume_watcher'):
            self.assertEqual(orchestrator.reconcile_interrupted_team_sessions(self.board), 1)
        state = teams.public_session_info(SID)
        self.assertIsNone(state['active_probe'])
        checkpoint = state['checkpoint']
        self.assertEqual(checkpoint['kind'], 'service_restart')
        self.assertEqual(checkpoint['dynamic_resume_role_id'], 'lead')
        self.assertEqual(checkpoint['pending_instruction'], '重新核对远端任务')
