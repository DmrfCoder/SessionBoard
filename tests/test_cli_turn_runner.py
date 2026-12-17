"""Unit tests for CliTurnRunner (Claude & Antigravity) and AppServerBridge Turbo / auto-fork / requestUserInput."""
import json
import os
from pathlib import Path
import shlex
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import app_server_bridge
import cli_turn_runner as runner_mod


class CliTurnRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_build_claude_and_antigravity_commands_support_modes_flags_and_dash_prompts(self):
        fork_cmd = runner_mod.build_claude_command(
            str(self.root),
            '-v 请检查这个开头带横杠的提示词',
            mode='fork',
            source_native_id='11111111-1111-4111-8111-111111111111',
            target_native_id='22222222-2222-4222-8222-222222222222',
            model='opus',
            effort='xhigh',
            read_only=True,
            claude_bin='/usr/local/bin/claude',
        )
        self.assertIn('-p', fork_cmd)
        self.assertEqual(fork_cmd[fork_cmd.index('--permission-mode') + 1], 'bypassPermissions')
        self.assertIn('--fork-session', fork_cmd)
        self.assertEqual(fork_cmd[fork_cmd.index('--resume') + 1], '11111111-1111-4111-8111-111111111111')
        self.assertEqual(fork_cmd[fork_cmd.index('--session-id') + 1], '22222222-2222-4222-8222-222222222222')
        self.assertEqual(fork_cmd[fork_cmd.index('--model') + 1], 'opus')
        self.assertEqual(fork_cmd[fork_cmd.index('--effort') + 1], 'xhigh')
        self.assertIn('--disallowedTools', fork_cmd)
        self.assertEqual(fork_cmd[-2:], ['--', '-v 请检查这个开头带横杠的提示词'])

        agy_cmd = runner_mod.build_antigravity_command(
            str(self.root),
            '--help 开头的提示词也不会被当成参数',
            mode='resume',
            target_native_id='33333333-3333-4333-8333-333333333333',
            model='gemini-4-neon-xhigh',
            effort='xhigh',
            extra_dirs=[self.root / 'uploads'],
            data_dir=self.root / 'data',
            agy_bin='/usr/local/bin/agy',
        )
        self.assertIn('--dangerously-skip-permissions', agy_cmd)
        self.assertEqual(agy_cmd[agy_cmd.index('--output-format') + 1], 'stream-json')
        self.assertEqual(agy_cmd[agy_cmd.index('--conversation') + 1], '33333333-3333-4333-8333-333333333333')
        self.assertEqual(agy_cmd[agy_cmd.index('--model') + 1], 'gemini-4-neon-xhigh')
        self.assertEqual(agy_cmd[agy_cmd.index('--effort') + 1], 'xhigh')
        self.assertEqual(agy_cmd[-1], '--prompt=--help 开头的提示词也不会被当成参数')

    def test_streaming_ndjson_runner_binds_session_id_and_completes_cleanly(self):
        fake_cli = self.root / 'fake_agy.py'
        fake_cli.write_text(
            '#!/usr/bin/env python3\n'
            'import json, sys\n'
            'print(json.dumps({"type": "system", "conversation_id": "aaaa1111-2222-4333-8444-555555555555", "model": "gemini-4-neon-high"}), flush=True)\n'
            'print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "已完成 CLI 流式输出"}]}}), flush=True)\n'
            'print(json.dumps({"type": "result", "result": "已完成 CLI 流式输出"}), flush=True)\n',
            encoding='utf-8',
        )
        fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IXUSR)

        changes = []
        bound = []
        completed = []
        done = threading.Event()

        def on_change(sid, **vals):
            changes.append((sid, vals))
            if vals.get('status') in {'completed', 'failed'}:
                done.set()

        with patch.object(runner_mod.antigravity_statusline, 'trigger_background_sample', return_value=False):
            r = runner_mod.CliTurnRunner(
                'antigravity',
                root_session_id='root-sid-1',
                cwd=str(self.root),
                command=[sys.executable, str(fake_cli)],
                env=dict(os.environ),
                turn_id='turn-1',
                data_dir=self.root,
                on_change=on_change,
                on_session_id=lambda nid, _r: bound.append(nid),
                on_complete=lambda active: completed.append(active.latest_text),
            )
            r.start()
            self.assertTrue(done.wait(timeout=5.0))

        self.assertEqual(bound, ['aaaa1111-2222-4333-8444-555555555555'])
        self.assertEqual(completed, ['已完成 CLI 流式输出'])
        self.assertEqual(changes[-1][1]['status'], 'completed')

    def test_interrupt_terminates_running_cli_process_group_immediately(self):
        sleeper = self.root / 'slow_cli.py'
        sleeper.write_text(
            '#!/usr/bin/env python3\n'
            'import json, time\n'
            'print(json.dumps({"session_id": "bbbb1111-2222-4333-8444-555555555555"}), flush=True)\n'
            'time.sleep(30)\n',
            encoding='utf-8',
        )
        sleeper.chmod(sleeper.stat().st_mode | stat.S_IXUSR)

        done = threading.Event()
        final_state = {}

        def on_change(_sid, **vals):
            final_state.update(vals)
            if vals.get('status') in {'completed', 'failed'}:
                done.set()

        r = runner_mod.CliTurnRunner(
            'claude',
            root_session_id='root-sid-2',
            cwd=str(self.root),
            command=[sys.executable, str(sleeper)],
            env=dict(os.environ),
            turn_id='turn-stop',
            data_dir=self.root,
            on_change=on_change,
        )
        r.start()
        self.assertTrue(r.session_ready.wait(timeout=5.0))
        t0 = time.monotonic()
        self.assertTrue(r.interrupt())
        self.assertTrue(done.wait(timeout=5.0))
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(final_state['status'], 'failed')
        self.assertTrue(final_state.get('stopped'))

    def test_claude_cli_runner_records_rate_limits_and_triggers_post_turn_sample(self):
        fake_claude = self.root / 'fake_claude_rl.py'
        fake_claude.write_text(
            '#!/usr/bin/env python3\n'
            'import json\n'
            'print(json.dumps({"type": "system", "session_id": "cccc1111-2222-4333-8444-555555555555"}), flush=True)\n'
            'print(json.dumps({"type": "result", "result": "ok", "rate_limits": '
            '{"five_hour": {"used_percentage": 40, "resets_at": 1795400000}, '
            '"seven_day": {"used_percentage": 20, "resets_at": 1795500000}}}), flush=True)\n',
            encoding='utf-8',
        )
        fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

        done = threading.Event()
        with patch.object(runner_mod.claude_statusline, 'trigger_background_sample', return_value=False) as bg:
            r = runner_mod.CliTurnRunner(
                'claude',
                root_session_id='root-sid-claude',
                cwd=str(self.root),
                command=[sys.executable, str(fake_claude)],
                env=dict(os.environ),
                turn_id='turn-claude-rl',
                data_dir=self.root,
                on_change=lambda _sid, **vals: done.set() if vals.get('status') in {'completed', 'failed'} else None,
            )
            r.start()
            self.assertTrue(done.wait(timeout=5.0))
            bg.assert_called_once_with(self.root, min_age=15)

        saved = json.loads((self.root / 'claude-plan-usage.json').read_text(encoding='utf-8'))
        self.assertEqual([w['remainingPercent'] for w in saved['windows']], [60, 80])
        self.assertEqual(saved['windows'][0]['resetsAt'], 1795400000)

    def test_extract_text_and_model_and_runner_ignore_synthetic_model(self):
        text, model = runner_mod._extract_text_and_model({
            'type': 'assistant',
            'message': {
                'model': '<synthetic>',
                'content': [{'type': 'text', 'text': "You've hit your 5-hour limit"}],
            },
        })
        self.assertEqual(text, "You've hit your 5-hour limit")
        self.assertIsNone(model)

        _, top_model = runner_mod._extract_text_and_model({'type': 'system', 'model': '<synthetic>'})
        self.assertIsNone(top_model)

        fake_claude = self.root / 'fake_claude_synth.py'
        fake_claude.write_text(
            '#!/usr/bin/env python3\n'
            'import json\n'
            'print(json.dumps({"type": "system", "session_id": "dddd1111-2222-4333-8444-555555555555", "model": "<synthetic>"}), flush=True)\n'
            'print(json.dumps({"type": "assistant", "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "You\'ve hit your 5-hour limit"}]}}), flush=True)\n'
            'print(json.dumps({"type": "result", "result": "You\'ve hit your 5-hour limit"}), flush=True)\n',
            encoding='utf-8',
        )
        fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)

        changes = []
        done = threading.Event()

        def on_change(sid, **vals):
            changes.append((sid, vals))
            if vals.get('status') in {'completed', 'failed'}:
                done.set()

        with patch.object(runner_mod.claude_statusline, 'trigger_background_sample', return_value=False):
            r = runner_mod.CliTurnRunner(
                'claude',
                root_session_id='root-sid-synth',
                cwd=str(self.root),
                command=[sys.executable, str(fake_claude)],
                env=dict(os.environ),
                turn_id='turn-synth',
                data_dir=self.root,
                on_change=on_change,
            )
            r.start()
            self.assertTrue(done.wait(timeout=5.0))

        self.assertIsNone(r.detected_model)
        for _, vals in changes:
            self.assertNotEqual(vals.get('model'), '<synthetic>')


class ReadOnlyShellTests(unittest.TestCase):
    def test_schedule_query_allowlist_checks_script_location_and_literal_query_arguments(self):
        script = shlex.quote(str(ROOT / 'scripts' / 'tower_schedule.py'))
        plugin = ROOT / 'plugins' / 'session-board-claude' / 'scripts'
        wrapper = shlex.quote(str(plugin / 'run-python.sh'))
        installed_script = shlex.quote(str(plugin / 'tower_schedule.py'))
        prefix = f'python3 -B {script}'
        valid = (
            f'{prefix} list --job-kind async_watch --format=json',
            f'{prefix} get sched_0123456789ab --limit 3',
            f'{prefix} runs --limit=10',
            f'{prefix} preview --cron "0 * * * *" --count 3',
            f'/bin/sh {wrapper} -B {installed_script} list',
            'python3 scripts/tower_schedule.py list',
        )
        invalid = (
            *(f'{prefix} {verb}' for verb in ('create', 'watch', 'update', 'pause', 'resume', 'delete', 'run-now')),
            f'{prefix} preview --json-file config.json',
            f'{prefix} preview --json-f=config.json',
            f'{prefix} list >/dev/null', f'{prefix} list 2>&1', f'{prefix} list </dev/null',
            f'{prefix} list --status "$(date)"', f'{prefix} list --status *',
            f'{prefix} list --port 12345',
            'python3 /tmp/tower_schedule.py list',
            f'/bin/sh /tmp/run-python.sh {installed_script} list',
            f'/bin/sh {wrapper} -B {script} list',
            'cd /tmp && python3 scripts/tower_schedule.py list',
        )
        for expected, commands in ((True, valid), (False, invalid)):
            for command in commands:
                with self.subTest(command=command):
                    self.assertIs(runner_mod.is_read_only_shell_command(command, cwd=ROOT), expected)

    def test_read_only_shell_allowlist(self):
        allowed = (
            'git diff', 'git diff --stat HEAD~1', 'git -C /repo --no-pager log -5 --oneline', 'git status --short',
            'git show HEAD:src/a.py', 'git branch -a', 'git stash list', 'git config --get user.name',
            'ls -la src && cat src/a.py | head -50', 'rg -n "TODO" src || true', 'grep -rn foo . 2>&1 | wc -l',
            "find . -name '*.py' -not -path './node_modules/*'", "sed -n '10,40p' src/a.py", 'cd web && npm test',
            'make test-py T="tests/test_a.py"', 'python3 -m pytest -q tests/test_a.py', 'npm run test:unit',
            'npx tsc --noEmit', 'go test ./...', './gradlew testDebugUnitTest', 'git diff >/dev/null 2>&1',
        )
        denied = (
            'git commit -m x', 'git checkout -- a.py', 'git branch -D old', 'git stash', 'git reset --hard',
            'git diff --output=/tmp/x', 'git config user.name x', 'rm -rf build', 'echo hi > a.txt', 'cat a >> b',
            'find . -name "*.pyc" -delete', "find . -exec rm {} \\;", "sed -i 's/a/b/' a.py", "sed -n 'w out' a",
            'sort -o out.txt in.txt', 'echo $(rm -rf x)', 'echo `id`', 'FOO=1 ls', 'sleep 1 &', 'tee a.txt',
            'python3 script.py', 'npm install', 'make build', 'make test install', 'curl https://x', 'cat <<EOF',
            '', 'ls; rm a',
        )
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                self.assertTrue(runner_mod.is_read_only_shell_command(cmd))
        for cmd in denied:
            with self.subTest(denied=cmd):
                self.assertFalse(runner_mod.is_read_only_shell_command(cmd))

    def test_build_command_keeps_bash_for_vetted_read_only_roles(self):
        def denied(**kw):
            cmd = runner_mod.build_claude_command('/tmp', '审查', read_only=True, claude_bin='/usr/bin/claude', **kw)
            return cmd[cmd.index('--disallowedTools') + 1]

        self.assertEqual(denied(permission_tier='ask', stdio_control=True, read_only_shell=True),
                         'Edit,Write,MultiEdit,NotebookEdit')
        # Without stdio control the runner cannot vet calls, so Bash is still removed.
        self.assertEqual(denied(read_only_shell=True), 'Bash,Edit,Write,NotebookEdit')
        self.assertEqual(denied(permission_tier='ask', stdio_control=True), 'Bash,Edit,Write,NotebookEdit')

    def test_team_roles_lose_claude_native_subagents(self):
        def denied(**kw):
            cmd = runner_mod.build_claude_command('/tmp', '派单', claude_bin='/usr/bin/claude', **kw)
            return cmd[cmd.index('--disallowedTools') + 1] if '--disallowedTools' in cmd else ''

        self.assertEqual(denied(deny_subagents=True), 'Agent,Task')
        self.assertEqual(denied(read_only=True, deny_subagents=True), 'Bash,Edit,Write,NotebookEdit,Agent,Task')
        self.assertEqual(denied(), '')
        cmd = runner_mod.build_claude_command('/tmp', '派单', claude_bin='/usr/bin/claude', deny_subagents=True)
        # The variadic --disallowedTools must not swallow the prompt.
        self.assertEqual(cmd[-2:], ['--', '派单'])

    def _decide(self, tool_name, tool_input, *, read_only_shell=True):
        runner = runner_mod.CliTurnRunner(
            'claude', root_session_id=None, cwd='/tmp', command=['claude'], read_only=True,
            read_only_shell=read_only_shell, stdio_control=True,
        )
        sent = []
        runner._send_control_response = lambda request_id, decision: sent.append(decision)
        runner._handle_can_use_tool('req-1', {'tool_name': tool_name, 'input': tool_input})
        return sent[0]['behavior'] if sent else None

    def test_runner_vets_tools_for_read_only_roles(self):
        self.assertEqual(self._decide('Bash', {'command': 'git diff HEAD'}), 'allow')
        self.assertEqual(self._decide('Bash', {'command': 'git commit -am x'}), 'deny')
        self.assertEqual(self._decide('Read', {'file_path': '/tmp/a.png'}), 'allow')
        self.assertEqual(self._decide('Skill', {'skill': 'jofun-app'}), 'allow')
        for tool in ('Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'mcp__x__delete'):
            self.assertEqual(self._decide(tool, {}), 'deny')
        # Board recap / read-only Q&A turns (no read_only_shell) keep denying Bash outright.
        self.assertEqual(self._decide('Bash', {'command': 'git diff'}, read_only_shell=False), 'deny')


class AppServerBridgeTurboTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_app_server_bridge_turbo_auto_fork_approval_auto_accept_and_question_roundtrip(self):
        fake_codex = self.root / 'fake_codex.py'
        log_out = self.root / 'rpc_received.jsonl'
        fake_codex.write_text(
            '#!/usr/bin/env python3\n'
            'import json, sys\n'
            f'log = open({str(log_out)!r}, "w", encoding="utf-8")\n'
            'for raw in sys.stdin:\n'
            '    msg = json.loads(raw)\n'
            '    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()\n'
            '    method = msg.get("method")\n'
            '    req_id = msg.get("id")\n'
            '    if method == "initialize":\n'
            '        print(json.dumps({"id": req_id, "result": {"serverInfo": {"name": "fake"}}}), flush=True)\n'
            '    elif method == "thread/resume":\n'
            '        print(json.dumps({"id": req_id, "error": {"code": -32000, "message": "thread already has an active writer"}}), flush=True)\n'
            '    elif method == "thread/fork":\n'
            '        print(json.dumps({"id": req_id, "result": {"thread": {"id": "forked-codex-uuid-999"}}}), flush=True)\n'
            '    elif method == "turn/start":\n'
            '        print(json.dumps({"id": req_id, "result": {"turn": {"id": "turn-codex-1"}}}), flush=True)\n'
            '        # Send residual approval RPC -> bridge must auto-accept in Turbo mode!\n'
            '        print(json.dumps({"id": 701, "method": "item/commandExecution/requestApproval", "params": {"command": ["pytest"]}}), flush=True)\n'
            '        app_reply = json.loads(sys.stdin.readline())\n'
            '        log.write(json.dumps(app_reply, ensure_ascii=False) + "\\n"); log.flush()\n'
            '        # Send structured user question RPC -> bridge exposes pending_questions() and waits for answer_question()!\n'
            '        print(json.dumps({"id": 702, "method": "item/tool/requestUserInput", "params": {"turnId": "turn-codex-1", "questions": [{"id": "q_env", "question": "部署到哪个环境？", "options": [{"label": "Staging"}, {"label": "Prod"}]}]}}), flush=True)\n'
            '        q_reply = json.loads(sys.stdin.readline())\n'
            '        log.write(json.dumps(q_reply, ensure_ascii=False) + "\\n"); log.flush()\n'
            '        ans = q_reply["result"]["answers"]["q_env"]["answers"][0]\n'
            '        print(json.dumps({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "已按选择部署到 " + ans}}}), flush=True)\n'
            '        print(json.dumps({"method": "turn/completed", "params": {"threadId": "forked-codex-uuid-999", "turn": {"id": "turn-codex-1", "status": "completed"}}}), flush=True)\n'
            '        break\n',
            encoding='utf-8',
        )
        fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

        forked = []
        completed_texts = []
        question_ready = threading.Event()
        turn_done = threading.Event()
        states = []

        def on_change(sid, **vals):
            states.append((sid, vals))
            if vals.get('awaiting_question') is True:
                question_ready.set()
            if vals.get('status') in {'completed', 'failed'}:
                turn_done.set()

        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            # fake_codex receives `app-server` as argv[1], which python ignores if we invoke fake_codex directly as executable!
            bridge = app_server_bridge.AppServerBridge(
                'root-codex-uuid-001',
                '请执行部署测试',
                on_change,
                self.root / 'companion.log',
                model='gpt-5',
                effort='high',
                root_session_id='root-codex-uuid-001',
                cwd=str(self.root),
                on_fork=forked.append,
                on_complete=lambda b: completed_texts.append(b.latest_agent_text),
            )
            bridge.start()
            self.assertTrue(question_ready.wait(timeout=5.0))
            pending = bridge.pending_questions()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]['questions'][0]['id'], 'q_env')

            res = bridge.answer_question({
                'question_id': pending[0]['id'],
                'answers': {'q_env': 'Staging'},
            })
            self.assertTrue(res['ok'])
            self.assertTrue(turn_done.wait(timeout=5.0))

        # Verify auto-fork bound forked-codex-uuid-999 while keeping all board callbacks keyed on root-codex-uuid-001
        self.assertEqual(forked, ['forked-codex-uuid-999'])
        self.assertTrue(all(sid == 'root-codex-uuid-001' for sid, _ in states))
        self.assertEqual(completed_texts, ['已按选择部署到 Staging'])
        self.assertEqual(states[-1][1]['status'], 'completed')

        sent_rpcs = [json.loads(line) for line in log_out.read_text(encoding='utf-8').splitlines()]
        by_method = {m['method']: m['params'] for m in sent_rpcs if 'method' in m and 'params' in m}
        self.assertEqual(by_method['thread/resume']['approvalPolicy'], 'never')
        self.assertEqual(by_method['thread/resume']['sandbox'], 'danger-full-access')
        self.assertEqual(by_method['thread/fork']['approvalPolicy'], 'never')
        self.assertEqual(by_method['turn/start']['threadId'], 'forked-codex-uuid-999')
        self.assertEqual(by_method['turn/start']['sandboxPolicy'], {'type': 'dangerFullAccess'})
        approval_reply = next(m for m in sent_rpcs if m.get('id') == 701)
        self.assertEqual(approval_reply['result'], {'decision': 'accept'})


if __name__ == '__main__':
    unittest.main()
