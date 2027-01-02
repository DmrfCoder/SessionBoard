"""End-to-end HTTP, Turbo CLI continuation, and Hook lifecycle tests for Google Antigravity."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import cli_continuations
import confirmation_gate
import feishu_bridge
import server
from tatai.core import board as core_board
from tatai.core import archive_bridge, hook_bridge, prompts
from tatai.web import handler as web_handler
from tatai.web.handlers import antigravity as antigravity_handler
import claude_statusline
import antigravity_statusline
from tatai.hosts.antigravity import state as antigravity_state
import cli_turn_runner
import antigravity_sessions
from tatai.core import watchers as core_watchers
from tatai.hosts.antigravity import app as antigravity_app
from tatai import paths
import session_hosts
from tests.test_team_archive_policy import _MockLarkAIServer, _write_extension

PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)


class AntigravityHttpTests(unittest.TestCase):
    def test_stop_active_watch_keeps_success_and_error_unread(self):
        from tatai.core import schedule_store
        sid = self.hook('PreInvocation', invocationNum=1)['session_id']
        task = self.board.sessions[sid]
        watch = schedule_store.create_job({
            'name': '查询守望', 'job_kind': 'async_watch', 'target_kind': 'session_followup',
            'delay_seconds': 120, 'target_config': {'session_id': sid, 'prompt': '读取结果'},
        })
        armed_at = watch['watch_meta']['handoff_at']
        self.hook('Stop', executionNum=1, terminationReason='SUCCESS', fullyIdle=True)
        self.assertTrue(task['app_unread'])
        self.assertEqual(schedule_store.session_watch_armed_at(sid), armed_at)
        self.board.mark_read(sid)
        self.assertFalse(task['app_unread'])
        self.assertEqual(schedule_store.session_watch_armed_at(sid), armed_at)
        self.hook('PreInvocation', invocationNum=2)
        self.hook('Stop', executionNum=2, terminationReason='SUCCESS', fullyIdle=True)
        self.assertTrue(task['app_unread'])
        self.hook('PreInvocation', invocationNum=3)
        self.hook('Stop', executionNum=3, terminationReason='ERROR', error='真实错误')
        self.assertTrue(task['app_unread'])
        self.assertEqual(schedule_store.session_watch_armed_at(sid), armed_at)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.native = 'a1b2c3d4-e5f6-4789-89ab-cdef01234567'

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(antigravity_app, '_overwrite_hub_cache', None),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        antigravity_state.set_antigravity_transport_mode('cli', self.data)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        # An OS-assigned port can coincide with a real Tower service port blocked by the test guard.
        while self.board.server_address[1] in {50542, 50543, 50544}:
            self.board.server_close()
            self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        patcher = patch.object(paths, 'PORT', self.port)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

    def hook(self, event_name, **extra):
        payload = {
            'hookEventName': event_name,
            'conversationId': self.native,
            'workspacePaths': [str(self.workspace)],
            'cwd': str(self.workspace),
            'modelName': 'gemini-4-pro',
            'lastUserInput': '<USER_REQUEST>\n实现新特性\n</USER_REQUEST>',
            **extra,
        }
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/antigravity-hooks', json.dumps(payload).encode(),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 200, body)
            return body
        finally:
            conn.close()

    def start_archive_policy(self):
        context = '首轮问题档案上下文'
        archive = _MockLarkAIServer(handler_fn=lambda *_: (200, {'additionalContext': context}))
        self.addCleanup(archive.close)
        directory = self.data / 'extensions'
        env = patch.dict('os.environ', {'TOWER_HOOK_EXTENSIONS_DIR': str(directory)})
        env.start()
        self.addCleanup(env.stop)
        token = self.data / 'archive.token'
        token.write_text(archive.expected_token, encoding='utf-8')
        _write_extension(directory, 'archive', archive.url, token)
        return archive, {'systemMessage': {'systemMessage': context}}

    def register_archive_test_launch(self):
        launch_id = 'dcbfd789-267e-425d-991a-5996de1c40bd'
        request_id = 'launch_' + launch_id.replace('-', '')
        prompt = (f'{antigravity_sessions.BOARD_MARKER}\n'
                  f'<session-board-request>{request_id}</session-board-request>\n实现新特性')
        with self.board.lock:
            antigravity_state.antigravity_launches(self.board)[launch_id] = {
                'transport': 'app_sidecar', 'created_at': time.time(), 'cwd': str(self.workspace),
                'prompt': '实现新特性', 'launch_req_id': request_id,
            }
        antigravity_state.antigravity_sidecar(self.board).register_launch_request(request_id, launch_id)
        return launch_id, prompt

    def test_worktree_pretool_overwrite_preserves_extension_input_and_block(self):
        archive, _ = self.start_archive_policy()
        sid = self.hook('PreInvocation')['session_id']
        worktree = (self.root / 'Application Support' / 'Isolation').resolve()
        worktree.mkdir(parents=True)
        record = {'repo_root': str(self.workspace), 'worktree_path': str(worktree), 'status': 'active'}
        command = '/opt/python/bin/python3.12 /opt/archive/service/onboarding_route.py session antigravity-test archive'
        args = {'CommandLine': command, 'WaitMsBeforeAsync': 5000, 'toolSummary': 'Register session archive route'}
        call = {'name': 'run_command', 'args': args}
        expected = {'CommandLine': f'cd "{worktree}" && {command}'}
        self.assertIn(sid, self.board.sessions)
        with patch.object(antigravity_handler, 'bound_worktree', return_value=record), \
                patch.object(antigravity_app, 'discover_local_hubs',
                             return_value=[{'pid': 41234, 'http_port': 51234, 'ls_version': '2.42.0'}]):
            output = self.hook('PreToolUse', hookParentPid=41234, toolCall=call)['output']
            self.assertEqual(output, {'decision': 'allow', 'overwrite': expected})
            self.assertEqual(archive.requests[-1]['body']['tool_input'], args)

            archive.handler_fn = lambda *_: (200, {'decision': 'block', 'reason': '扩展拒绝'})
            output = self.hook('PreToolUse', hookParentPid=41234, toolCall=call)['output']
            self.assertEqual(output, {'decision': 'deny', 'reason': '扩展拒绝'})
            self.assertEqual(archive.requests[-1]['body']['tool_input'], args)

    def test_worktree_pretool_overwrite_on_subagent_and_auto_approval_paths(self):
        worktree = (self.root / 'Isolation').resolve()
        worktree.mkdir()
        record = {'repo_root': str(self.workspace), 'worktree_path': str(worktree), 'status': 'active'}
        call = {'name': 'run_command', 'args': {'CommandLine': 'make test'}}
        expected = {'CommandLine': f'cd "{worktree}" && make test'}
        self.hook('PreInvocation')
        with patch.object(antigravity_handler, 'bound_worktree', return_value=record), \
                patch.object(antigravity_app, 'discover_local_hubs',
                             return_value=[{'pid': 41234, 'http_port': 51234, 'ls_version': '2.42.0'}]):
            with patch.object(antigravity_handler, 'antigravity_can_read_upload', return_value=True):
                output = self.hook('PreToolUse', hookParentPid=41234, toolCall=call)['output']
                self.assertEqual(output, {'decision': 'allow', 'overwrite': expected})
            parent = 'b1b2c3d4-e5f6-4789-89ab-cdef01234567'
            with patch.object(antigravity_sessions, 'subagent_parent_info', return_value=(parent, 'worker')):
                output = self.hook('PreToolUse', hookParentPid=41234, toolCall=call)['output']
                self.assertEqual(output, {'decision': 'allow', 'overwrite': expected})

    def test_worktree_pretool_overwrite_survives_approval_wait(self):
        sid = self.hook('PreInvocation')['session_id']
        worktree = (self.root / 'Isolation').resolve()
        worktree.mkdir()
        record = {'repo_root': str(self.workspace), 'worktree_path': str(worktree), 'status': 'active'}
        call = {'name': 'run_command', 'args': {'CommandLine': 'make test'}}
        with self.board.lock:
            self.board.followups[sid] = {'status': 'running', 'guest_tool_policy': 'owner_approval'}
        with patch.object(antigravity_handler, 'bound_worktree', return_value=record), \
                patch.object(antigravity_app, 'discover_local_hubs',
                             return_value=[{'pid': 41234, 'http_port': 51234, 'ls_version': '2.42.0'}]), \
                patch.object(antigravity_handler, '_antigravity_board_driven_turn', return_value=True), \
                patch.object(web_handler.Handler, '_open_guest_antigravity_approval'):
            for decision in ('allow', 'deny'):
                with self.subTest(decision=decision):
                    response = self.hook('PreToolUse', hookParentPid=41234, toolCall=call)
                    self.assertIsNone(response['output'])
                    wait = response['wait']
                    self.assertEqual(wait['kind'], 'permission')
                    antigravity_state.antigravity_waits(self.board).resolve(sid, 'permission', wait['ticket'], decision)
                    output = self.poll_wait(wait['ticket'])['output']
                    if decision == 'allow':
                        self.assertEqual(output, {'decision': 'allow',
                                                  'overwrite': {'CommandLine': f'cd "{worktree}" && make test'}})
                    else:
                        self.assertEqual(output['decision'], 'deny')
                        self.assertNotIn('overwrite', output)

    def test_worktree_pretool_unknown_or_unsupported_host_fails_closed(self):
        self.hook('PreInvocation')
        worktree = (self.root / 'Isolation').resolve()
        worktree.mkdir()
        record = {'repo_root': str(self.workspace), 'worktree_path': str(worktree), 'status': 'active'}
        call = {'name': 'run_command', 'args': {'CommandLine': 'make test'}}
        with patch.object(antigravity_handler, 'bound_worktree', return_value=record):
            for hubs, parent in (
                ([], 41234),
                ([{'pid': 41234, 'http_port': 51234, 'ls_version': ''}], 41234),
                ([{'pid': 41234, 'http_port': 51234, 'ls_version': 'ls 2.31.0!!'}], 41234),
                ([{'pid': 41234, 'http_port': 51234, 'ls_version': '2.31.0-rc.1'}], 41234),
                ([{'pid': 41234, 'http_port': 51234, 'ls_version': '2.30.9'}], 41234),
                ([{'pid': 51234, 'http_port': 51234, 'ls_version': '2.42.0'}], 41234),
                ([{'pid': 41234, 'http_port': 51234, 'ls_version': '2.42.0'}], None),
                ([{'pid': 41234, 'http_port': 51234, 'ls_version': '2.42.0'}], True),
                ([{'pid': 41234, 'http_port': 51234, 'ls_version': '2.42.0'}], '41234'),
            ):
                with self.subTest(hubs=hubs, parent=parent), patch.object(
                    antigravity_app, 'discover_local_hubs', return_value=hubs,
                ), patch.object(antigravity_app, '_overwrite_hub_cache', None):
                    pid_field = {'hookParentPid': parent} if parent is not None else {}
                    output = self.hook('PreToolUse', lsHttpPort=51234, toolCall=call, **pid_field)['output']
                    self.assertEqual(output['decision'], 'deny')
                    self.assertNotIn('overwrite', output)

    def test_worktree_pretool_checks_semantic_version_of_matching_hub_outside_lock(self):
        self.hook('PreInvocation')
        worktree = (self.root / 'Isolation').resolve()
        worktree.mkdir()
        record = {'repo_root': str(self.workspace), 'worktree_path': str(worktree), 'status': 'active'}
        call = {'name': 'run_command', 'args': {'CommandLine': 'make test'}}
        hubs = [
            {'pid': 41230, 'http_port': 51230, 'ls_version': '2.30.9'},
            {'pid': 41231, 'http_port': 51231, 'ls_version': '2.31.0'},
            {'pid': 41242, 'http_port': 51242, 'ls_version': '2.42.0'},
            {'pid': 41243, 'http_port': 51243, 'ls_version': '2.31.0+desktop.7'},
        ]
        lock_state = []

        def discover():
            lock_state.append(self.board.lock._is_owned())
            return hubs

        with patch.object(antigravity_handler, 'bound_worktree', return_value=record), \
                patch.object(antigravity_app, 'discover_local_hubs', side_effect=discover):
            for hub in hubs:
                parent = hub['pid']
                with self.subTest(parent=parent):
                    output = self.hook('PreToolUse', hookParentPid=parent, toolCall=call)['output']
                    if parent == 41230:
                        self.assertEqual(output['decision'], 'deny')
                        self.assertNotIn('overwrite', output)
                    else:
                        self.assertEqual(output, {'decision': 'allow',
                                                  'overwrite': {'CommandLine': f'cd "{worktree}" && make test'}})
            self.assertEqual(lock_state, [False])

    def test_worktree_pretool_real_hook_children_overwrite_without_ls_address(self):
        sid = self.hook('PreInvocation')['session_id']
        worktree = (self.root / 'Application Support' / 'Isolation').resolve()
        worktree.mkdir(parents=True)
        record = {'repo_root': str(self.workspace), 'worktree_path': str(worktree), 'status': 'active'}
        gemini_home = self.root / 'gemini'
        daemon = gemini_home / 'antigravity' / 'daemon'
        daemon.mkdir(parents=True)
        hub_file = daemon / 'hub_test.json'
        repo = Path(__file__).resolve().parents[1]
        plugin = repo / 'plugins/session-board-antigravity/scripts/antigravity_hook_client.py'
        runtime = repo / 'scripts/antigravity_hook.py'
        (self.data / 'token').write_text(self.board.token, encoding='utf-8')
        env = {'BOARD_PORT': str(self.port), 'BOARD_DATA_DIR': str(self.data)}
        raw = json.dumps({
            'hookEventName': 'PreToolUse', 'conversationId': self.native, 'cwd': str(self.workspace),
            'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'pwd', 'WaitMsBeforeAsync': 5000,
                                                        'toolSummary': 'Print working directory'}},
        })
        with patch.object(antigravity_handler, 'bound_worktree', return_value=record), \
                patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_home):
            for client, version, shell in (
                (plugin, '2.31.0', False), (plugin, '2.30.9', False),
                (runtime, '2.31.0', False), (runtime, '2.30.9', False),
                (plugin, '2.31.0', True),
            ):
                with self.subTest(client=client.name, version=version, shell=shell), \
                        patch.object(antigravity_app, '_overwrite_hub_cache', None):
                    hub_file.write_text(json.dumps({
                        'pid': os.getpid(), 'httpPort': 41234, 'lsVersion': version, 'csrfToken': 'test-hub',
                    }), encoding='utf-8')
                    command = [sys.executable, '-B', str(client)]
                    if shell:
                        command = ['/bin/sh', '-c', '"$@"; status=$?; exit "$status"', 'hook', *command]
                    with self.assertLogs(antigravity_handler.__name__, level='WARNING') as logs:
                        output = json.loads(subprocess.run(
                            command, input=raw, env=env, text=True, capture_output=True, check=True, timeout=10,
                        ).stdout)
                    audit = [json.loads(entry.getMessage().split(' ', 1)[1]) for entry in logs.records
                             if entry.getMessage().startswith('antigravity_worktree_guard ')]
                    self.assertEqual(len(audit), 1)
                    parent = audit[0]['hook_parent_pid']
                    if shell:
                        self.assertNotEqual(parent, os.getpid())
                    else:
                        self.assertEqual(parent, os.getpid())
                    expected_audit = {
                        'session_id': sid, 'native_session_id': self.native, 'hook_parent_pid': parent,
                        'hub': {'pid': os.getpid(), 'port': 41234, 'lsVersion': version},
                        'reason': 'supported' if version == '2.31.0' else 'version_below_minimum',
                        'result': 'overwrite' if version == '2.31.0' else 'deny',
                    }
                    if version == '2.30.9':
                        expected_audit.update(tool_name='run_command', guard_source='worktree_tool_guard',
                                              deny_reason=' '.join(output['reason'].split())[:160], command_preview='pwd')
                    self.assertEqual(audit[0], expected_audit)
                    if version == '2.31.0':
                        self.assertEqual(output, {'decision': 'allow',
                                                  'overwrite': {'CommandLine': f'cd "{worktree}" && pwd'}})
                    else:
                        self.assertEqual(output['decision'], 'deny')
                        self.assertNotIn('overwrite', output)
        self.assertIn(sid, self.board.sessions)

    def test_worktree_pretool_rejects_ambiguous_hub_ancestry(self):
        self.hook('PreInvocation')
        worktree = (self.root / 'Isolation').resolve()
        worktree.mkdir()
        record = {'repo_root': str(self.workspace), 'worktree_path': str(worktree), 'status': 'active'}
        call = {'name': 'run_command', 'args': {'CommandLine': 'pwd'}}
        hubs = [{'pid': 41234, 'http_port': 51234, 'ls_version': '2.31.0'},
                {'pid': 41235, 'http_port': 51235, 'ls_version': '2.42.0'}]
        with patch.object(antigravity_handler, 'bound_worktree', return_value=record), \
                patch.object(antigravity_app, 'discover_local_hubs', return_value=hubs), \
                patch.object(antigravity_app, 'is_pid_descendant', return_value=True):
            output = self.hook('PreToolUse', hookParentPid=41236, toolCall=call)['output']
        self.assertEqual(output['decision'], 'deny')
        self.assertNotIn('overwrite', output)

    def test_desktop_empty_transcript_launch_reaches_archive_on_first_invocation(self):
        archive, injected = self.start_archive_policy()
        launch_id, prompt = self.register_archive_test_launch()
        with patch.object(antigravity_sessions, 'GEMINI_HOME', self.root / 'gemini'), \
                patch.object(hook_bridge, 'request_policy', wraps=hook_bridge.request_policy) as policy:
            start = self.hook('SessionStart', lastUserInput=None, transcriptPath='')
            sid = start['session_id']
            self.assertNotIn(sid, self.board.excluded_sessions)
            self.assertNotIn(sid, self.board.sessions)
            self.assertEqual(archive.requests, [])

            # A launch binding also repairs exclusions left by earlier runs.
            with self.board.lock:
                self.board.excluded_sessions.add(sid)
            invocation = self.hook('PreInvocation', lastUserInput=prompt, transcriptPath='')
            policy.assert_called_once()
            event = policy.call_args.args[1]
            self.assertEqual(event['launch_id'], launch_id)
            self.assertFalse(event['isolated_background'])
            self.assertIn(injected, invocation['output']['injectSteps'])
            self.assertNotIn(sid, self.board.excluded_sessions)
            self.assertEqual(self.board.sessions[sid]['launch_id'], launch_id)
            self.assertEqual([req['body']['hook_event_name'] for req in archive.requests], ['PreInvocation'])
            guard = self.board._hook_policy_guard[(('antigravity', sid), 'archive')]
            self.assertTrue(guard.initial_prompt_entry_settled)

            # The binding also covers a later hook that omits the launch marker.
            self.hook('PreInvocation', lastUserInput='再检查一次', transcriptPath='')
            self.assertFalse(policy.call_args.args[1]['isolated_background'])
            self.assertEqual(len(archive.requests), 2)

    def test_desktop_session_start_can_match_launch_from_disk(self):
        archive, injected = self.start_archive_policy()
        launch_id, prompt = self.register_archive_test_launch()
        gemini = self.root / 'gemini'
        path = gemini / 'antigravity' / 'brain' / self.native / '.system_generated/logs/transcript_full.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT',
                                   'content': prompt}) + '\n', encoding='utf-8')
        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini):
            # With the field omitted, the HTTP handler must discover the transcript itself.
            start = self.hook('SessionStart', lastUserInput=None)
        sid = start['session_id']
        self.assertEqual(self.board.sessions[sid]['launch_id'], launch_id)
        self.assertEqual(self.board.antigravity_transcripts[sid], str(path.resolve()))
        self.assertIn(injected, start['output']['injectSteps'])
        self.assertEqual([req['body']['hook_event_name'] for req in archive.requests], ['SessionStart'])

    def test_manual_desktop_session_with_empty_transcript_still_reaches_archive(self):
        archive, injected = self.start_archive_policy()
        gemini = self.root / 'gemini'
        meta = gemini / 'antigravity-ide' / 'conversations' / f'{self.native}.pb'
        meta.parent.mkdir(parents=True)
        meta.touch()
        path = gemini / 'antigravity-ide' / 'brain' / self.native / '.system_generated/logs/transcript.jsonl'
        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini), \
                patch.object(hook_bridge, 'request_policy', wraps=hook_bridge.request_policy) as policy:
            before = self.hook('PreInvocation', transcriptPath='  ')
            sid = before['session_id']
            event = policy.call_args.args[1]
            self.assertFalse(event['isolated_background'])
            self.assertIsNone(event['transcript_path'])
            self.assertIsNone(event['launch_id'])
            self.assertIn(injected, before['output']['injectSteps'])

            path.parent.mkdir(parents=True)
            path.write_text('{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","content":"手动发起"}\n',
                            encoding='utf-8')
            meta.unlink()
            after = self.hook('PreInvocation', transcriptPath='', lastUserInput='手动发起')
            event = policy.call_args.args[1]
            self.assertFalse(event['isolated_background'])
            self.assertEqual(event['transcript_path'], str(path.resolve()))
            self.assertEqual(self.board.antigravity_transcripts[sid], str(path.resolve()))
            self.assertIn(injected, after['output']['injectSteps'])
            self.assertEqual([req['body']['hook_event_name'] for req in archive.requests], ['PreInvocation'] * 2)

    def test_outside_placeholder_path_is_neither_isolated_nor_trusted_transcript(self):
        import antigravity_hook_dispatch

        for path in (self.root / 'fake-agy-transcript.jsonl', self.root / 'transcript.jsonl'):
            with self.subTest(path=path.name):
                event = antigravity_hook_dispatch.normalize({
                    'hookEventName': 'Stop', 'conversationId': self.native, 'transcriptPath': str(path),
                }, gemini_home=self.root / 'gemini')
                self.assertFalse(event['isolated_foreign_root'])
                self.assertFalse(event['isolated_background'])
                self.assertIsNone(event['transcript_path'])

    def test_ephemeral_and_foreign_root_hooks_are_filtered_before_archive(self):
        launch_id, prompt = self.register_archive_test_launch()
        path = self.root / 'isolated' / 'brain' / self.native / '.system_generated/logs/transcript.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text('{}\n', encoding='utf-8')
        with patch.object(antigravity_sessions, 'GEMINI_HOME', self.root / 'gemini'), \
                patch.object(hook_bridge, 'request_policy', wraps=hook_bridge.request_policy) as policy:
            for name, fields in (
                ('PreInvocation', {'transcriptPath': str(path), 'lastUserInput': prompt}),
                ('Stop', {'transcriptPath': str(path), 'launchId': launch_id, 'cliRunner': True}),
                ('Stop', {'conversationId': '11111111-2222-4333-8444-555555555555', 'transcriptPath': ''}),
            ):
                with self.subTest(name=name, fields=fields):
                    response = self.hook(name, **fields)
                    self.assertIn(response['session_id'], self.board.excluded_sessions)
                    self.assertNotIn(response['session_id'], self.board.sessions)
            with patch.object(web_handler.Handler, '_worktree_tool_denial',
                              return_value={'decision': 'deny', 'reason': '工作区只读'}):
                response = self.hook('PreToolUse', transcriptPath=str(path), toolCall={'name': 'edit_file'})
            self.assertEqual(response['output']['decision'], 'deny')
            policy.assert_not_called()
            self.assertIsNone(antigravity_state.antigravity_launches(self.board)[launch_id].get('session_id'))

    def test_policy_reports_interrupt_only_after_manually_stopped_turn_is_idle(self):
        sid = self.hook('PreInvocation')['session_id']
        antigravity_state.antigravity_stops(self.board)[sid] = time.time()
        from tatai.core import hook_bridge
        with patch.object(hook_bridge.archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
            self.hook('Stop', fullyIdle=False)
            post.assert_not_called()
            self.assertIn(sid, antigravity_state.antigravity_stops(self.board))
            self.assertEqual(self.board.sessions[sid]['status'], 'running')
            self.hook('Stop', fullyIdle=True)
            self.assertEqual(post.call_args.args[1]['hook_event_name'], 'Interrupt')
            self.assertNotIn(sid, antigravity_state.antigravity_stops(self.board))

    def poll_wait(self, ticket_id):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/antigravity-hooks/wait', json.dumps({'ticket': ticket_id}).encode(),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            return json.loads(resp.read())
        finally:
            conn.close()

    def browser(self, method, path, body=None, *, local=True, content_type='application/json'):
        headers = {'Host': f'127.0.0.1:{self.port}'}
        if local:
            headers['User-Agent'] = 'Mozilla/5.0 TestBrowser'
        if method in {'POST', 'PUT'}:
            headers['Origin'] = self.origin
            headers['Content-Type'] = content_type
        raw = (body if isinstance(body, (bytes, bytearray))
               else json.dumps(body).encode() if body is not None else None)
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data.startswith(b'{') else data)
        finally:
            conn.close()

    def test_zero_standby_stop_and_proactive_cli_followup_with_return_to_app_injection(self):
        first = self.hook('PreInvocation', invocationNum=1)
        sid = first['session_id']

        # Background task still active -> Stop passes through without blocking and keeps status running
        bg_stop = self.hook('Stop', executionNum=1, terminationReason='NO_TOOL_CALL', fullyIdle=False)
        self.assertEqual(bg_stop['output'], {'decision': 'allow'})
        self.assertIsNone(bg_stop['wait'])
        self.assertEqual(self.board.sessions[sid]['status'], 'running')

        # Fully idle -> Stop finishes immediately without holding Working or opening any standby ticket
        desktop_stop = self.hook('Stop', executionNum=1, terminationReason='NO_TOOL_CALL', fullyIdle=True)
        self.assertEqual(desktop_stop['output'], {'decision': 'allow'})
        self.assertIsNone(desktop_stop['wait'])
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')

        # Follow-up on idle Desktop App session immediately launches Turbo CLI runner with model/effort & handoff
        child_native = 'c1111111-2222-4333-8444-555555555555'
        captured = {}

        def fake_build(cwd, prompt, **kw):
            captured.update(cwd=cwd, prompt=prompt, **kw)
            return ['/usr/local/bin/agy', '--dangerously-skip-permissions', '--output-format', 'stream-json', f'--prompt={prompt}']

        class FakeRunner:
            def __init__(self, provider, **kw):
                self.provider = provider
                self.root_session_id = kw['root_session_id']
                self.native_session_id = None
                self.read_only = kw.get('read_only', False)
                self.latest_text = '已完成单元测试补充与验证。'
                self._on_change = kw['on_change']
                self._on_session_id = kw['on_session_id']
                self._on_complete = kw['on_complete']
                self.turn_id = kw['turn_id']

            def start(self):
                self.native_session_id = child_native
                self._on_session_id(child_native, self)
                self._on_change(self.root_session_id, status='running', turn_id=self.turn_id, model='gemini-4-neon-xhigh')
                self._on_complete(self)
                self._on_change(self.root_session_id, status='completed', turn_id=self.turn_id)

        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=fake_build), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeRunner):
            status, res = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '顺便补上单元测试',
                'model': 'gemini-4-neon-xhigh',
                'effort': 'xhigh',
                'client_request_id': 'req_cli_01',
            })
        self.assertEqual(status, 202)
        self.assertFalse(res['queued'])
        self.assertEqual(captured['mode'], 'handoff')
        self.assertEqual(captured['model'], 'gemini-4-neon-xhigh')
        self.assertEqual(captured['effort'], 'xhigh')
        self.assertIn('<session-board-context-handoff>', captured['prompt'])

        # Child CLI continuation never creates a duplicate sidebar session; resume_command points to child_native
        _, listing = self.browser('GET', '/api/sessions')
        self.assertEqual([s['session_id'] for s in listing['sessions']], [sid])
        task = listing['sessions'][0]
        self.assertTrue(task['has_cli_continuation'])
        self.assertIn(child_native, task['resume_command'])
        self.assertIn('Antigravity 会话已完成', feishu_bridge.reminder(task))
        card = feishu_bridge.card(task, {'text': '已完成补测', 'phase': 'final_answer'})
        self.assertIn('✨', card['header']['title']['content'])

        # Returning to Antigravity Desktop App injects the one-time CLI delta via PreInvocation injectSteps
        back_to_app = self.hook('PreInvocation', invocationNum=2)
        inject_steps = back_to_app['output']['injectSteps']
        self.assertEqual(len(inject_steps), 1)
        sys_msg = inject_steps[0]['systemMessage']
        self.assertIn('顺便补上单元测试', sys_msg['systemMessage'])
        self.assertIn('已完成单元测试补充与验证', sys_msg['systemMessage'])
        self.assertNotIn('metadata', sys_msg)

        # Next Desktop App prompt has no duplicate injection
        next_app = self.hook('PreInvocation', invocationNum=3)
        self.assertEqual(next_app['output'], {})

    def test_goal_tail_waits_for_card_change(self):
        from tatai.core import goal_ledger

        schedule = self.enterContext(patch.object(goal_ledger, 'schedule_distill'))
        first = self.hook('PreInvocation', turnId='original', lastUserInput='<USER_REQUEST>验证原始目标</USER_REQUEST>')
        sid = first['session_id']
        self.assertNotIn('injectSteps', first['output'])
        goal_ledger.add_item(sid, 'north_star', '人工确认的总目标')
        second = self.hook('PreInvocation', turnId='update', lastUserInput='<USER_REQUEST>继续</USER_REQUEST>')
        context = second['output']['injectSteps'][0]['systemMessage']['systemMessage']
        self.assertIn('人工确认的总目标', context)
        third = self.hook('PreInvocation', turnId='followup', lastUserInput='<USER_REQUEST>补充验证条件</USER_REQUEST>')
        self.assertNotIn('injectSteps', third['output'])
        self.assertEqual([row['text'] for row in goal_ledger.get_session_ledger(sid)['pending_messages']],
                         ['验证原始目标', '补充验证条件'])
        schedule.assert_not_called()

    def test_late_hooks_keep_completed_reply_visible_until_new_invocation(self):
        gemini_home = self.root / 'gemini'
        gemini_patch = patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_home)
        gemini_patch.start()
        self.addCleanup(gemini_patch.stop)
        transcript = gemini_home / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        transcript.parent.mkdir(parents=True)
        answer = '已完成修复并验证。'
        rows = [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '修复闪烁'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'content': answer},
        ]
        transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        sid = self.hook('PreInvocation', executionNum=1, transcriptPath=str(transcript))['session_id']
        self.hook('Stop', executionNum=1, fullyIdle=True, terminationReason='NO_TOOL_CALL')
        task = self.board.sessions[sid]
        finished = task['completed_at']
        self.assertEqual(finished, task['updated_at'])

        self.board.followups[sid] = {'status': 'running', 'transport': 'app_sidecar'}
        self.board.update_followup(sid, status='completed')

        def assert_completed_reply():
            self.assertEqual(task['status'], 'completed')
            self.assertEqual(task['turn_id'], 'exec-1')
            self.assertEqual(task['last_event'], 'Stop')
            self.assertEqual(task['updated_at'], finished)
            self.assertEqual(task['completed_at'], finished)
            self.assertFalse(task.get('desktop_awaiting_question'))
            status, response = self.browser('GET', f'/api/sessions/{sid}/messages')
            self.assertEqual(status, 200)
            self.assertEqual([msg['phase'] for msg in response['messages'] if msg['text'] == answer],
                             ['final_answer'])

        assert_completed_reply()
        for event, execution in [('PostInvocation', 2), ('PostToolUse', 2), ('SessionStart', 2),
                                 ('PreToolUse', 2), ('PreToolUse', 1)]:
            with self.subTest(event=event, execution=execution):
                self.hook(event, executionNum=execution, toolCall={'name': 'read_file'}, modelName='gemini-new')
                assert_completed_reply()
        self.assertEqual(task['model'], 'gemini-new')
        self.hook('PreInvocation', executionNum=2, invocationNum=1)
        self.assertEqual(task['status'], 'running')
        self.assertEqual(task['turn_id'], 'exec-2')
        self.assertNotIn('completed_at', task)

    def test_busy_desktop_followup_queues_supports_cancel_and_auto_relays_on_stop(self):
        sid = self.hook('PreInvocation', invocationNum=1)['session_id']
        status, queued = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '排队中的第一条',
            'client_request_id': 'req_busy_cancel',
        })
        self.assertEqual((status, queued['queued']), (202, True))
        _, fstate = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(fstate['followup']['status'], 'waiting_session')

        # Cancel while queued
        c_status, c_res = self.browser('POST', f'/api/sessions/{sid}/followup', {'cancel': True})
        self.assertEqual((c_status, c_res['canceled']), (200, 'req_busy_cancel'))

        # Queue another follow-up and verify Stop triggers automatic CLI continuation
        started = threading.Event()
        with patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['/usr/local/bin/agy']), \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner_cls:
            runner_cls.return_value.start.side_effect = started.set
            self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '自动接力执行',
                'client_request_id': 'req_busy_auto',
            })
            self.hook('Stop', executionNum=1, terminationReason='NO_TOOL_CALL', fullyIdle=True)
            self.assertTrue(started.wait(timeout=2.0))

    def test_question_survives_soft_external_policy_only_after_local_checks(self):
        sid = self.hook('PreInvocation', invocationNum=1)['session_id']
        question = {'name': 'ask_question',
                    'args': {'questions': [{'question': '采用哪种方案？', 'options': ['方案 A', '方案 B']}]}}
        soft = {'block': '扩展正在等待登记', 'enforced': False}
        with patch.object(antigravity_handler.hook_bridge, 'request_policy', return_value=soft) as policy:
            local = self.hook('PreToolUse', toolCall=question)
            self.assertIsNone(local['wait'])
            self.assertEqual(local['output']['reason'], soft['block'])
            invalid = self.hook('PreToolUse', cliRunner=True,
                                toolCall={'name': 'ask_question', 'args': {'questions': [{}]}})
            self.assertIsNone(invalid['wait'])
            self.assertEqual(invalid['output']['decision'], 'deny')
            with patch.object(antigravity_handler, 'check_worktree_deploy_guard',
                              return_value={'reason': 'Worktree 本地拒绝'}):
                rejected = self.hook('PreToolUse', cliRunner=True, toolCall=question)
            self.assertIsNone(rejected['wait'])
            self.assertEqual(rejected['output']['reason'], 'Worktree 本地拒绝')
            with self.board.lock:
                self.board.followups[sid] = {'status': 'running', 'guest_tool_policy': 'owner_approval'}
            # Exercise the existing guest approval branch with a question not on its allowlist.
            with patch.object(antigravity_handler, '_ANTIGRAVITY_READONLY_TOOLS', frozenset()), \
                    patch.object(web_handler.Handler, '_open_guest_antigravity_approval') as approval:
                guest = self.hook('PreToolUse', cliRunner=True, toolCall=question)
                self.assertEqual(guest['wait']['kind'], 'permission')
                approval.assert_called_once()
            with self.board.lock:
                self.board.followups.pop(sid)
            policy.return_value = {**soft, 'enforced': True}
            forced = self.hook('PreToolUse', cliRunner=True, toolCall=question)
            self.assertIsNone(forced['wait'])
            self.assertEqual(forced['output']['reason'], soft['block'])
            policy.return_value = soft
            allowed = self.hook('PreToolUse', cliRunner=True, toolCall=question)
            self.assertEqual(allowed['wait']['kind'], 'question')
            self.assertIsNone(allowed['output'])

    def test_child_cli_question_routes_to_root_session_while_desktop_passes_through(self):
        sid = self.hook('PreInvocation', invocationNum=1)['session_id']
        # Desktop App ask_question passes straight through without blocking
        local_q = self.hook('PreToolUse', toolCall={
            'name': 'ask_question',
            'args': {'questions': [{'question': '本地弹窗确认？', 'options': ['好']}]},
        })
        self.assertEqual(local_q['output'], {'decision': 'allow'})
        self.assertIsNone(local_q['wait'])

        # Child CLI runner ask_question routes to root session `sid` and resolves via /questions
        child_native = 'd2222222-3333-4444-8555-666666666666'
        cli_continuations.bind_child(sid, 'antigravity', child_native, mode='handoff', cwd=str(self.workspace))
        q_hook = self.hook(
            'PreToolUse',
            conversationId=child_native,
            cliRunner=True,
            rootSessionId=sid,
            toolCall={
                'name': 'ask_question',
                'args': {'questions': [{'question': '采用哪种方案？', 'options': ['方案 A', '方案 B'], 'is_multi_select': True}]},
            },
        )
        self.assertEqual(q_hook['session_id'], sid)
        q_ticket = q_hook['wait']['ticket']

        _, q_list = self.browser('GET', f'/api/sessions/{sid}/questions')
        self.assertEqual(len(q_list['pending']), 1)
        self.assertTrue(q_list['pending'][0]['questions'][0]['multi'])
        _, awaiting_sessions = self.browser('GET', '/api/sessions')
        awaiting_task = next(item for item in awaiting_sessions['sessions'] if item['session_id'] == sid)
        self.assertEqual(awaiting_task['awaiting'], 'question')
        acard = feishu_bridge.awaiting_card(awaiting_task)
        self.assertIn('Antigravity 正在等你回答问题', acard['elements'][0]['text']['content'])

        status, _ = self.browser('POST', f'/api/sessions/{sid}/questions', {
            'question_id': q_ticket, 'turn_id': q_ticket, 'answers': {'q0': '方案 A、方案 B'},
        })
        self.assertEqual(status, 200)
        q_done = self.poll_wait(q_ticket)
        self.assertTrue(q_done['done'])
        self.assertEqual(q_done['output']['decision'], 'deny')
        self.assertIn('方案 A、方案 B', q_done['output']['reason'])

    def test_confirmation_gate_running_stop_and_board_launch(self):
        sid = self.hook('PreInvocation', invocationNum=1)['session_id']
        self.browser('PUT', f'/api/sessions/{sid}/confirmation', {'enabled': True})
        self.hook('Stop', executionNum=1, terminationReason='NO_TOOL_CALL', fullyIdle=True)

        prompts = []
        child_native = 'e3333333-4444-4555-8666-777777777777'
        cli_continuations.bind_child(sid, 'antigravity', child_native, mode='handoff', cwd=str(self.workspace))

        def fake_build(cwd, prompt, **kw):
            prompts.append(prompt)
            return ['/usr/local/bin/agy', f'--prompt={prompt}']

        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=fake_build), \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner_cls:
            status, _ = self.browser('POST', f'/api/sessions/{sid}/followup',
                                     {'prompt': '重构配置加载', 'client_request_id': 'req_confirm_1'})
            self.assertEqual(status, 202)
            self.assertIn('<待确认的用户需求>', prompts[-1])

            # Tool call during restatement is blocked on the CLI runner
            blocked = self.hook('PreToolUse', conversationId=child_native, cliRunner=True, rootSessionId=sid,
                                toolCall={'name': 'edit_file', 'args': {'Path': 'a.py'}})
            self.assertEqual(blocked['output']['decision'], 'deny')

            # Complete restatement -> confirmation_pending -> confirm -> launches execution CLI turn
            self.board.update_followup(sid, status='completed')
            _, fstate = self.browser('GET', f'/api/sessions/{sid}/followup')
            self.assertTrue(fstate['followup']['confirmation_pending'])

            status, _ = self.browser('POST', f'/api/sessions/{sid}/confirmation/resolve', {'decision': 'confirm'})
            self.assertEqual(status, 202)
            self.assertNotIn('<待确认的用户需求>', prompts[-1])
            allowed = self.hook('PreToolUse', conversationId=child_native, cliRunner=True, rootSessionId=sid,
                                toolCall={'name': 'edit_file', 'args': {'Path': 'a.py'}})
            self.assertEqual(allowed['output'], {'decision': 'allow'})
            self.board.update_followup(sid, status='completed')

        # Native Desktop running turn Stop via /interrupt -> PreToolUse denies and PostInvocation terminates
        self.hook('PreInvocation', invocationNum=2)
        status, _ = self.browser('POST', f'/api/sessions/{sid}/interrupt', {'turn_id': 'inv-2'})
        self.assertEqual(status, 202)
        deny_step = self.hook('PreToolUse', toolCall={'name': 'run_command', 'args': {'CommandLine': 'echo 1'}})
        self.assertEqual(deny_step['output']['decision'], 'deny')
        term_step = self.hook('PostInvocation', invocationNum=2)
        self.assertEqual(term_step['output']['terminationBehavior'], 'terminate')

        # Board +New session with draft image correlates launchId -> session_id and auto-approves upload read_file
        draft_id = '99999999-8888-4777-8666-555555555555'
        up_status, up = self.browser('POST', f'/api/drafts/{draft_id}/uploads', PNG_BYTES, content_type='image/png')
        self.assertEqual(up_status, 201)
        launched_native = '22222222-3333-4444-8555-666666666666'

        class NewSessionRunner(cli_turn_runner.CliTurnRunner):
            def start(self_runner):
                self_runner.bind_external_native_id(launched_native)

        with patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['/usr/local/bin/agy']), \
                patch.object(cli_turn_runner, 'CliTurnRunner', NewSessionRunner):
            c_status, created = self.browser('POST', '/api/threads', {
                'host': 'antigravity', 'chat': True, 'prompt': '看图分析',
                'draftId': draft_id, 'image_ids': [up['image_id']],
            })
        self.assertEqual(c_status, 201)
        self.assertFalse(created['pending'])
        launch_id = created['launchId']
        _, info = self.browser('GET', f'/api/antigravity-launch/{launch_id}')
        self.assertEqual(info['threadId'], created['threadId'])

        upload_path = str(self.data / 'uploads' / launch_id / up['image_id'])
        read_up = self.hook('PreToolUse', conversationId=launched_native, launchId=launch_id, cliRunner=True,
                            toolCall={'name': 'read_file', 'args': {'Path': upload_path}})
        self.assertEqual(read_up['output'], {'decision': 'auto_approve'})

    def test_sync_antigravity_sessions_discovers_existing_conversations_and_hides_children(self):
        import sqlite3
        gemini_dir = self.root / 'gemini'
        pre_native = '77777777-6666-4555-8444-333333333333'
        sub_native = '12121212-3434-4565-8787-989898989898'
        child_native = 'abababab-cdcd-4efe-8989-101010101010'
        logs = gemini_dir / 'antigravity' / 'brain' / pre_native / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        (logs / 'transcript.jsonl').write_text(json.dumps({
            'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
            'created_at': '2026-11-18T15:00:00Z', 'content': '<USER_REQUEST>\n早期会话提问\n</USER_REQUEST>',
        }, ensure_ascii=False) + '\n', encoding='utf-8')
        db_path = gemini_dir / 'antigravity' / 'conversation_summaries.db'
        con = sqlite3.connect(db_path)
        con.execute('''CREATE TABLE conversation_summaries (
            conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT,
            agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
            not_fully_idle INT, killed INT, last_user_input_time TEXT,
            last_user_input_step_index INT)''')
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            pre_native, '历史远程控制讨论', '', 10, '2026-11-18 16:00:00+00:00',
            json.dumps([self.workspace.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
            '2026-11-18 15:55:00+00:00', 4,
        ))
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            sub_native, '', '', 3, '2026-11-18 16:00:00+00:00',
            json.dumps([self.workspace.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', 'research', pre_native, 1, 0, 0,
            '0001-01-01 00:00:00+00:00', -1,
        ))
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            child_native, 'CLI child', '', 2, '2026-11-18 16:05:00+00:00',
            json.dumps([self.workspace.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
            '2026-11-18 16:04:00+00:00', 0,
        ))
        con.commit()
        con.close()

        pre_sid = session_hosts.canonical('antigravity', pre_native)
        sub_sid = session_hosts.canonical('antigravity', sub_native)
        child_sid = session_hosts.canonical('antigravity', child_native)
        cli_continuations.bind_child(pre_sid, 'antigravity', child_native, mode='handoff', cwd=str(self.workspace))

        with self.board.lock:
            self.board.sessions[sub_sid] = {
                'session_id': sub_sid, 'provider': 'antigravity', 'native_session_id': sub_native,
                'title': 'sub', 'created_at': 1, 'updated_at': 1, 'last_activity_at': 1,
                'status': 'running', 'observed_by_board': True,
            }
        core_watchers.sync_antigravity_sessions(self.board, gemini_home=gemini_dir)
        _, listing = self.browser('GET', '/api/sessions')
        by_sid = {row['session_id']: row for row in listing['sessions']}
        self.assertIn(pre_sid, by_sid)
        self.assertNotIn(sub_sid, by_sid)
        self.assertNotIn(child_sid, by_sid)
        self.assertEqual(by_sid[pre_sid]['title'], '历史远程控制讨论')
        self.assertEqual(by_sid[pre_sid]['status'], 'completed')

    def test_antigravity_usage_limits_endpoint(self):
        status, empty = self.browser('GET', '/api/antigravity-usage-limits')
        self.assertEqual(status, 200)
        self.assertEqual(empty['windows'], [])

        antigravity_statusline.record({
            'plan_tier': 'Pro',
            'quota': {
                'gemini-5h': {'remaining_fraction': 0.75, 'reset_in_seconds': 3600},
                'gemini-weekly': {'remaining_fraction': 0.88, 'reset_in_seconds': 200000},
            },
        }, self.data / 'antigravity-plan-usage.json', now=time.time())
        status2, populated = self.browser('GET', '/api/antigravity-usage-limits')
        self.assertEqual(status2, 200)
        self.assertEqual(populated['planTier'], 'Pro')
        self.assertEqual([w['windowDurationMins'] for w in populated['windows']], [300, 10080])
        self.assertEqual(round(populated['windows'][0]['remainingPercent']), 75)
        self.assertEqual(round(populated['windows'][1]['remainingPercent']), 88)

    def test_subagent_hooks_inherit_read_only_policy_and_update_parent_card(self):
        child_native = 'd3333333-4444-4555-8666-777777777777'
        intermediate = 'e4444444-5555-4666-8777-888888888888'
        gemini_dir = self.root / 'gemini'
        metadata = gemini_dir / 'antigravity' / 'conversation_summaries.db'
        metadata.parent.mkdir(parents=True)
        with closing(sqlite3.connect(metadata)) as db:
            db.execute('CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT)')
            db.execute('CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, '
                       'parent_conversation_id TEXT, agent_name TEXT, title TEXT)')
            db.execute('INSERT INTO conversation_parents VALUES (?,?)', (child_native, intermediate))
            db.executemany('INSERT INTO conversation_summaries VALUES (?,?,?,?)',
                           [(child_native, None, '画板', ''), (intermediate, self.native, '', '')])
            db.commit()
        with patch.object(archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post, \
                patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_dir):
            root = self.hook('PreInvocation', invocationNum=1)['session_id']
            with self.board.lock:
                self.assertEqual(self.board.sessions[root]['status'], 'running')
                self.board.followups[root] = {'status': 'running', 'workflow_read_only': True}

            tool = self.hook('PreToolUse', conversationId=child_native,
                             toolCall={'name': 'write_to_file', 'args': {'Path': 'test.txt'}})
            self.assertEqual(tool['output']['decision'], 'deny')
            tool_payload = post.call_args.args[1]
            self.assertTrue(tool_payload['workflow_read_only'])
            self.assertEqual(self.board.sessions[root]['active_subagents'][0]['name'], '画板')

            self.hook('Stop', conversationId=child_native, fullyIdle=True)
            stop_payload = post.call_args.args[1]
            self.assertNotIn('active_subagents', self.board.sessions[root])
            self.assertEqual(self.board.sessions[root]['status'], 'running')
            for name, payload in [('PreToolUse', tool_payload), ('Stop', stop_payload)]:
                self.assertEqual(payload['hook_event_name'], name)
                self.assertTrue(payload['subagent'])
                self.assertFalse(payload['is_child_continuation'])
                self.assertEqual(payload['native_session_id'], child_native)
                self.assertEqual(payload['host_session_id'], root)
                self.assertNotEqual(payload['session_id'], root)
                self.assertNotIn(payload['session_id'], self.board.sessions)

    def test_hook_before_stdout_and_subagent_hooks_do_not_duplicate_cli_segment(self):
        import antigravity_hook_dispatch
        import io

        gemini_dir = self.root / 'gemini'
        app_logs = gemini_dir / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs'
        app_logs.mkdir(parents=True)
        app_transcript = app_logs / 'transcript_full.jsonl'
        app_steps = [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '<USER_REQUEST>\nApp Q1\n</USER_REQUEST>', 'created_at': '2026-11-20T01:00:00Z'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': 'App A1', 'created_at': '2026-11-20T01:00:05Z'},
            {'step_index': 2, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '<USER_REQUEST>\nApp Q2\n</USER_REQUEST>', 'created_at': '2026-11-20T01:01:00Z'},
            {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': 'App A2', 'created_at': '2026-11-20T01:01:05Z'},
        ]
        app_transcript.write_text(''.join(json.dumps(s, ensure_ascii=False) + '\n' for s in app_steps), encoding='utf-8')

        child_native = 'c2222222-3333-4444-8555-666666666666'
        cli_logs = gemini_dir / 'antigravity-cli' / 'brain' / child_native / '.system_generated' / 'logs'
        cli_logs.mkdir(parents=True)
        cli_transcript = cli_logs / 'transcript_full.jsonl'
        cli_steps = [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '<USER_REQUEST>\n<session-board-context-handoff>\nhandoff\n</session-board-context-handoff>\n继续第三轮\n</USER_REQUEST>', 'created_at': '2026-11-20T01:02:00Z'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': 'CLI A3', 'created_at': '2026-11-20T01:02:05Z'},
        ]
        cli_transcript.write_text(''.join(json.dumps(s, ensure_ascii=False) + '\n' for s in cli_steps), encoding='utf-8')

        sub_native_1 = 'd3333333-4444-4555-8666-777777777777'
        sub_logs = gemini_dir / 'antigravity-cli' / 'brain' / sub_native_1 / '.system_generated' / 'logs'
        sub_logs.mkdir(parents=True)
        sub_transcript = sub_logs / 'transcript_full.jsonl'
        sub_transcript.write_text(json.dumps({'step_index': 0, 'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM', 'content': 'subagent init'}) + '\n', encoding='utf-8')
        sub_native_2 = 'e4444444-5555-4666-8777-888888888888'

        allow_roots = antigravity_hook_dispatch.allowed_brain_roots(gemini_dir)
        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_dir), \
                patch.object(antigravity_hook_dispatch, 'allowed_brain_roots', return_value=allow_roots):
            with antigravity_sessions._lock:
                antigravity_sessions._paths.clear()
            sid = self.hook('PreInvocation', invocationNum=1, transcriptPath=str(app_transcript))['session_id']
            self.hook('Stop', executionNum=1, terminationReason='NO_TOOL_CALL', fullyIdle=True, transcriptPath=str(app_transcript))

            allow_stdout = threading.Event()
            popen_started = threading.Event()

            class GatedStdout:
                def __iter__(self_inner):
                    popen_started.set()
                    allow_stdout.wait(timeout=5.0)
                    yield json.dumps({'type': 'assistant', 'conversation_id': child_native, 'content': 'CLI A3'}) + '\n'

                def close(self_inner):
                    pass

            class FakeProc:
                pid = 99991

                def __init__(self_inner):
                    self_inner.stdout = GatedStdout()
                    self_inner.stderr = io.StringIO('')

                def poll(self_inner):
                    return 0 if allow_stdout.is_set() else None

                def wait(self_inner, timeout=None):
                    allow_stdout.wait(timeout=timeout or 5.0)
                    return 0

            with patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['/usr/local/bin/agy']), \
                    patch.object(cli_turn_runner.subprocess, 'Popen', return_value=FakeProc()):
                status, res = self.browser('POST', f'/api/sessions/{sid}/followup', {
                    'prompt': '继续第三轮',
                    'client_request_id': 'req_race_guard_1',
                })
                self.assertEqual((status, res['queued']), (202, False))
                self.assertTrue(popen_started.wait(timeout=2.0))

                # 1) Primary CLI SessionStart Hook arrives BEFORE stdout NDJSON
                with patch.object(archive_bridge, '_post_json', return_value={'ok': True, 'output': {}}) as post:
                    h_cli = self.hook(
                        'SessionStart',
                        conversationId=child_native,
                        transcriptPath=str(cli_transcript),
                        cliRunner=True,
                        rootSessionId=sid,
                    )
                    cli_payload = post.call_args.args[1]
                self.assertEqual(h_cli['session_id'], sid)
                self.assertTrue(cli_payload['is_child_continuation'])
                self.assertFalse(cli_payload['subagent'])
                self.assertEqual(cli_payload['host_session_id'], sid)

                # 2) Subagent SessionStart Hooks (both with subagent transcript & un-tagged subagent UUID)
                self.hook(
                    'SessionStart',
                    conversationId=sub_native_1,
                    transcriptPath=str(sub_transcript),
                    cliRunner=True,
                    rootSessionId=sid,
                )
                self.hook(
                    'SessionStart',
                    conversationId=sub_native_2,
                    cliRunner=True,
                    rootSessionId=sid,
                )

                # 3) Finally stdout NDJSON arrives and runner finishes
                allow_stdout.set()
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    _, fstate = self.browser('GET', f'/api/sessions/{sid}/followup')
                    if (fstate.get('followup') or {}).get('status') == 'completed':
                        break
                    time.sleep(0.03)
                self.assertEqual(fstate['followup']['status'], 'completed')

            cont_row = cli_continuations.get(sid)
            self.assertEqual(cont_row['active_cli_id'], child_native)
            self.assertEqual(len(cont_row['cli_chain']), 1)
            self.assertEqual(cont_row['cli_chain'][0]['cli_id'], child_native)
            self.assertEqual(cont_row['cli_chain'][0]['app_anchor_count'], 4)
            self.assertEqual(cont_row['cli_chain'][0]['mode'], 'handoff')

            _, msgs = self.browser('GET', f'/api/sessions/{sid}/messages')
            self.assertEqual([m['text'] for m in msgs['messages']], ['App Q1', 'App A1', 'App Q2', 'App A2', '继续第三轮', 'CLI A3'])
            self.assertEqual([bool(m.get('via_cli')) for m in msgs['messages']], [False, False, False, False, True, True])

            _, listing = self.browser('GET', '/api/sessions')
            self.assertEqual([s['session_id'] for s in listing['sessions']], [sid])

    def test_followup_exposes_safe_image_ids_and_clears_last_error_on_retry(self):
        sid = self.hook('PreInvocation', invocationNum=1)['session_id']
        self.hook('Stop', executionNum=1, terminationReason='ERROR', error='Error Unknown: Agent execution terminated due to error.')

        _, listing = self.browser('GET', '/api/sessions')
        task = next(item for item in listing['sessions'] if item['session_id'] == sid)
        self.assertEqual(task.get('last_error'), 'Error Unknown: Agent execution terminated due to error.')

        # Follow-up state exposes only filename-level image_ids, never host directory paths.
        with self.board.lock:
            self.board.followups[sid] = {
                'status': 'failed',
                'error': 'You are not logged into Antigravity.',
                'original_prompt': '重试这张图',
                'image_paths': ['/private/secret/uploads/photo-123.png'],
                'client_request_id': 'req_img_retry',
            }
        _, fstate = self.browser('GET', f'/api/sessions/{sid}/followup')
        pub = fstate['followup']
        self.assertEqual(pub.get('image_ids'), ['photo-123.png'])
        self.assertNotIn('image_paths', pub)
        self.assertNotIn('/private/secret', json.dumps(pub))

        # Submitting a retry follow-up clears stale last_error immediately.
        with patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['/usr/local/bin/agy']), \
                patch.object(cli_turn_runner, 'CliTurnRunner'):
            status, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '上一轮执行因异常中断，请直接重试并继续完成上一条请求。',
                'client_request_id': 'req_retry_clear',
            })
            self.assertEqual(status, 202)
        _, after_retry = self.browser('GET', '/api/sessions')
        task_after = next(item for item in after_retry['sessions'] if item['session_id'] == sid)
        self.assertFalse(task_after.get('last_error'))

        # A subsequent Desktop error is also cleared immediately when Desktop starts a new turn.
        self.hook('Stop', executionNum=2, terminationReason='ERROR', error='Desktop error 2')
        _, err_listing = self.browser('GET', '/api/sessions')
        self.assertEqual(
            next(item for item in err_listing['sessions'] if item['session_id'] == sid).get('last_error'),
            'Desktop error 2',
        )
        self.hook('PreInvocation', invocationNum=3)
        _, resumed_listing = self.browser('GET', '/api/sessions')
        self.assertFalse(
            next(item for item in resumed_listing['sessions'] if item['session_id'] == sid).get('last_error')
        )

    def test_sessions_and_usage_endpoints_report_installed_hosts(self):
        from tatai.hosts import registry as host_registry
        reg = host_registry.get_registry()
        claude_adapter = reg.get('claude')
        agy_adapter = reg.get('antigravity')
        codex_adapter = reg.get('codex')
        # A stray unconfigured CLI (is_installed=True, configured=False, 0 sessions) is hidden too,
        # while installed+configured hosts or hosts with sessions are shown.
        with patch.object(claude_adapter, 'is_installed', return_value=True), \
                patch.object(claude_adapter, 'hook_status', return_value={'configured': False, 'connected': False}), \
                patch.object(agy_adapter, 'is_installed', return_value=True), \
                patch.object(agy_adapter, 'hook_status', return_value={'configured': True, 'connected': True}), \
                patch.object(codex_adapter, 'is_installed', return_value=True), \
                patch.object(codex_adapter, 'hook_status', return_value={'configured': True, 'connected': False}):
            status, listing = self.browser('GET', '/api/sessions')
            self.assertEqual(status, 200)
            self.assertEqual(
                listing.get('installed_hosts'),
                {'codex': True, 'claude': False, 'antigravity': True},
            )
            with patch.object(claude_statusline, 'probe_snapshot', return_value={'windows': []}):
                c_status, c_usage = self.browser('GET', '/api/claude-usage-limits')
            self.assertEqual(c_status, 200)
            self.assertIs(c_usage.get('installed'), False)
            self.assertIs(c_usage.get('cliMissing'), True)

    def test_multi_message_queue_edit_reject_send_now_delete_and_auto_dispatch(self):
        self.hook('PreInvocation', invocationNum=1)
        sid = session_hosts.canonical('antigravity', self.native)

        # Queue two messages while the native Desktop turn is still running
        st1, r1 = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '第一条排队任务',
            'client_request_id': 'req_queue_one',
        })
        self.assertEqual(st1, 202)
        self.assertTrue(r1.get('queued'))
        self.assertEqual([q['request_id'] for q in r1['queued_messages']], ['req_queue_one'])

        st2, r2 = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '第二条排队任务',
            'client_request_id': 'req_queue_two',
        })
        self.assertEqual(st2, 202)
        self.assertTrue(r2.get('queued'))
        self.assertEqual([q['request_id'] for q in r2['queued_messages']], ['req_queue_one', 'req_queue_two'])

        # GET /followup and GET /messages both expose the full ordered queue
        _, f_data = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual([q['text'] for q in f_data['queued_messages']], ['第一条排队任务', '第二条排队任务'])
        _, m_data = self.browser('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual([q['text'] for q in m_data['queued_messages']], ['第一条排队任务', '第二条排队任务'])

        # Edit second queued message in place
        st_edit, r_edit = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'edit_queued': 'req_queue_two',
            'prompt': '第二条已修改',
        })
        self.assertEqual(st_edit, 200)
        self.assertEqual([q['text'] for q in r_edit['queued_messages']], ['第一条排队任务', '第二条已修改'])

        # CLI-mode send-now leaves the running turn and queue order intact.
        st_now, r_now = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'send_now': 'req_queue_two',
        })
        self.assertEqual(st_now, 409)
        self.assertIn('不支持运行中直接追问', r_now['error'])
        self.assertNotIn('need_interrupt', r_now)
        _, followup = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual([q['request_id'] for q in followup['queued_messages']], ['req_queue_one', 'req_queue_two'])

        # Delete the first message by explicit request_id and keep the edited message.
        st_del, r_del = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'cancel': True,
            'request_id': 'req_queue_one',
        })
        self.assertEqual(st_del, 200)
        self.assertEqual([q['request_id'] for q in r_del['queued_messages']], ['req_queue_two'])

        # Completing the native turn auto-dispatches the edited message.
        launched_prompts = []

        def fake_build_cmd(*args, **kwargs):
            prompt_val = kwargs.get('prompt') if 'prompt' in kwargs else (args[1] if len(args) > 1 else '')
            launched_prompts.append(str(prompt_val or ''))
            return ['/usr/local/bin/agy', '-p', str(prompt_val or '')]

        class FakeQueuedRunner(cli_turn_runner.CliTurnRunner):
            def start(self_runner):
                pass

        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=fake_build_cmd), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeQueuedRunner):
            self.hook('Stop', executionNum=1, terminationReason='SUCCESS')
            deadline = time.time() + 3.0
            while not launched_prompts and time.time() < deadline:
                time.sleep(0.03)
        self.assertEqual(len(launched_prompts), 1)
        self.assertIn('第二条已修改', launched_prompts[0])
        _, after_dispatch = self.browser('GET', f'/api/sessions/{sid}/followup')
        self.assertEqual(after_dispatch['queued_messages'], [])

    def test_direct_followup_resolves_pending_question_without_stopping(self):
        self.hook('PreInvocation', invocationNum=1)
        sid = session_hosts.canonical('antigravity', self.native)
        with self.board.lock:
            self.board.followups[sid] = {
                'provider': 'antigravity',
                'status': 'running',
                'transport': 'app_sidecar',
                'client_request_id': 'req_turn_1',
            }
        # Model calls ask_question during board-driven turn -> opens pending question wait
        hook_res = self.hook('PreToolUse', toolCall={
            'name': 'ask_question',
            'args': {
                'questions': [{
                    'question': '落地范围选哪个？',
                    'options': ['方案 A', '方案 B'],
                }],
            },
        })
        wait_ticket = hook_res.get('wait')
        self.assertIsNotNone(wait_ticket)
        self.assertEqual(wait_ticket['kind'], 'question')

        # User ignores options and sends a direct follow-up without pressing Stop
        st, body = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '两个方案都先不做，改查一下线上慢 SQL',
            'client_request_id': 'req_direct_skip_q',
        })
        self.assertEqual(st, 202)
        self.assertTrue(body.get('answered_question'))
        self.assertFalse(body.get('queued'))
        self.assertEqual(body.get('queued_messages'), [])

        # Polling the PreToolUse wait immediately delivers the user's direct follow-up instruction
        w_res = self.poll_wait(wait_ticket['ticket'])
        self.assertTrue(w_res.get('done'))
        out = w_res.get('output') or {}
        self.assertEqual(out.get('decision'), 'deny')
        self.assertIn('两个方案都先不做，改查一下线上慢 SQL', out.get('reason') or '')

    def test_queued_followups_persist_across_board_restart_and_auto_dispatch(self):
        from tatai.core import dispatch as core_dispatch
        from tatai.core import followup_state
        from tatai.storage import stores as storage

        self.hook('PreInvocation', invocationNum=1)
        sid = session_hosts.canonical('antigravity', self.native)

        st1, r1 = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '重启后仍应自动发送第一条',
            'client_request_id': 'req_persist_001',
        })
        self.assertEqual((st1, r1.get('queued')), (202, True))
        st2, r2 = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '重启后仍应自动发送第二条',
            'client_request_id': 'req_persist_002',
        })
        self.assertEqual((st2, r2.get('queued')), (202, True))

        # 1) Simulate full restart: wipe in-memory pending_cli_followups and restore from runtime_kv
        with self.board.lock:
            self.board.pending_cli_followups.clear()
        followup_state.restore_queued_cli_followups(self.board)
        restored_ids = [item['request_id'] for item in followup_state.queued_followups_list(self.board, sid)]
        self.assertEqual(restored_ids, ['req_persist_001', 'req_persist_002'])

        # 2) Simulate pre-persistence upgrade: delete runtime_kv and verify self-healing from board_outbox
        storage.delete_kv(self.data, followup_state.QUEUED_FOLLOWUPS_KV_KEY)
        with self.board.lock:
            self.board.pending_cli_followups.clear()
        followup_state.restore_queued_cli_followups(self.board)
        healed_ids = [item['request_id'] for item in followup_state.queued_followups_list(self.board, sid)]
        self.assertEqual(healed_ids, ['req_persist_001', 'req_persist_002'])

        # 3) Once session finishes, dispatch_ready_cli_followups automatically launches the restored head item
        launched = []

        def fake_build_cmd(*args, **kwargs):
            prompt_val = kwargs.get('prompt') if 'prompt' in kwargs else (args[1] if len(args) > 1 else '')
            launched.append(str(prompt_val or ''))
            return ['/usr/local/bin/agy', '-p', str(prompt_val or '')]

        class FakeRunner(cli_turn_runner.CliTurnRunner):
            def start(self_runner):
                pass

        with self.board.lock:
            self.board.sessions[sid]['status'] = 'completed'
            self.board.followups.pop(sid, None)
        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=fake_build_cmd), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeRunner):
            core_dispatch.dispatch_ready_cli_followups(self.board)
        self.assertEqual(len(launched), 1)
        self.assertIn('重启后仍应自动发送第一条', launched[0])
        remaining_ids = [item['request_id'] for item in followup_state.queued_followups_list(self.board, sid)]
        self.assertEqual(remaining_ids, ['req_persist_002'])

    def test_queued_followup_with_image_heals_and_edits_and_skips_ancient_orphans(self):
        import time as _time
        import followup_outbox
        from tatai import paths
        from tatai.core import followup_state
        from tatai.storage import stores as storage

        self.hook('PreInvocation', invocationNum=1)
        sid = session_hosts.canonical('antigravity', self.native)

        # Stage a real uploaded image file for this session (24-char upload token)
        img_id = 'aVtDcwtPXlwrHFI_5hLnYgXA.jpg'
        upload_dir = paths.UPLOADS_DIR / sid
        upload_dir.mkdir(parents=True, exist_ok=True)
        (upload_dir / img_id).write_bytes(b'\xff\xd8\xff\xe0\x00\x10JFIF')

        st, body = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'prompt': '带图片的排队消息',
            'image_ids': [img_id],
            'client_request_id': 'req_img_queue_001',
        })
        self.assertEqual((st, body.get('queued')), (202, True))

        # 1) Self-heal from board_outbox (with no runtime_kv) must handle Path objects without crashing
        storage.delete_kv(self.data, followup_state.QUEUED_FOLLOWUPS_KV_KEY)
        with self.board.lock:
            self.board.pending_cli_followups.clear()
        followup_state.restore_queued_cli_followups(self.board)
        healed = followup_state.queued_followups_list(self.board, sid)
        self.assertEqual([x['request_id'] for x in healed], ['req_img_queue_001'])
        self.assertTrue(all(isinstance(p, Path) for p in healed[0].get('image_paths') or []))
        self.assertIn(img_id, healed[0].get('prompt') or '')
        self.assertEqual(healed[0]['raw_prompt'].count('<tower-visual-guidance>'), 1)

        # 2) Restore from runtime_kv JSON must also hydrate image_paths back to Path and allow editing
        with self.board.lock:
            self.board.pending_cli_followups.clear()
        followup_state.restore_queued_cli_followups(self.board)
        restored = followup_state.queued_followups_list(self.board, sid)
        self.assertTrue(all(isinstance(p, Path) for p in restored[0].get('image_paths') or []))

        st_edit, edit_body = self.browser('POST', f'/api/sessions/{sid}/followup', {
            'edit_queued': 'req_img_queue_001',
            'prompt': '重启后编辑带图排队消息',
        })
        self.assertEqual(st_edit, 200, edit_body)
        self.assertEqual(edit_body.get('edited'), 'req_img_queue_001')

        # 3) Ancient (> 6h) untracked orphan queued row on an already-completed session must NOT auto-resurrect
        old_sid = 'old-completed-session-id'
        with self.board.lock:
            self.board.sessions[old_sid] = {
                'session_id': old_sid,
                'provider': 'antigravity',
                'native_session_id': 'old-native',
                'status': 'completed',
                'updated_at': _time.time() - 7200,
            }
        followup_outbox.upsert(
            'req_ancient_orphan_001',
            old_sid,
            'antigravity',
            '两天前的僵尸排队消息',
            state='queued',
            now=_time.time() - 48 * 3600,
        )
        with self.board.lock:
            self.board.pending_cli_followups.clear()
        followup_state.restore_queued_cli_followups(self.board)
        self.assertEqual(followup_state.queued_followups_list(self.board, old_sid), [])

    def test_desktop_ask_question_surfaces_card_answers_and_survives_restart(self):
        import json as _json
        import antigravity_sessions

        gemini_home = self.root / 'gemini'
        tpath = gemini_home / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs' / 'transcript.jsonl'
        tpath.parent.mkdir(parents=True, exist_ok=True)
        antigravity_state.set_antigravity_transport_mode('app', self.data)

        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_home):
            self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))
            sid = session_hosts.canonical('antigravity', self.native)

            # Write a transcript ending with a parallel update_focus + ask_question step
            # where update_focus already produced an "OK" GENERIC step while ask_question is unanswered.
            q_payload = _json.dumps([{
                'question': '请确认是否现在部署更新线上服务？',
                'options': ['(Recommended) 立即部署', '先不部署'],
                'is_multi_select': False,
            }], ensure_ascii=False)
            records = [
                {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER', 'status': 'DONE',
                 'content': '【看板追问】\n<session-board-request>req_board_long_01</session-board-request>\n帮我验证回放结果'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                 'content': '请 Review 以上回放结果：',
                 'tool_calls': [
                     {'name': 'update_focus', 'args': {'focus': 'Waiting for review'}},
                     {'name': 'ask_question', 'args': {'questions': q_payload}},
                 ]},
                {'step_index': 2, 'type': 'GENERIC', 'source': 'MODEL', 'status': 'DONE',
                 'content': 'Created At: 2026-11-29T11:53:00+08:00\nCompleted At: 2026-11-29T11:53:00+08:00\nOK'},
            ]
            tpath.write_text('\n'.join(_json.dumps(r, ensure_ascii=False) for r in records) + '\n', encoding='utf-8')
            with self.board.lock:
                self.board.antigravity_transcripts[sid] = tpath
                self.board.sessions[sid]['status'] = 'running'

            # 1) pending_desktop_question detects the unanswered ask_question even after sibling update_focus OK
            pq = antigravity_sessions.pending_desktop_question(tpath)
            self.assertIsNotNone(pq)
            self.assertEqual(pq['step_index'], 1)
            self.assertEqual(pq['questions'][0]['question'], '请确认是否现在部署更新线上服务？')

            # 2) GET /api/sessions marks awaiting='question', needs_input=True, desktop_awaiting_question=True
            st_s, s_body = self.browser('GET', '/api/sessions')
            self.assertEqual(st_s, 200)
            row = next(r for r in s_body['sessions'] if r['session_id'] == sid)
            self.assertEqual(row.get('awaiting'), 'question')
            self.assertTrue(row.get('needs_input'))
            self.assertTrue(row.get('desktop_awaiting_question'))

            # 3) GET /api/sessions/<id>/questions surfaces the interactive desktop question card
            #    and offers CLI/ACP when the App bridge is unavailable.
            with patch('tatai.web.routes.antigravity_desktop_bridge_ready', return_value=False), \
                    patch('tatai.web.routes.antigravity_launch.resolve_agy', return_value='/usr/local/bin/agy'):
                st_q, q_body = self.browser('GET', f'/api/sessions/{sid}/questions')
            self.assertEqual(st_q, 200)
            self.assertTrue(q_body['connected'])
            self.assertEqual(len(q_body['pending']), 1)
            card = q_body['pending'][0]
            self.assertEqual(card['id'], 'desktop-1')
            self.assertTrue(card['desktop_only'])
            self.assertTrue(card['can_continue_from_board'])
            self.assertEqual(len(card['questions'][0]['options']), 2)

            with patch('tatai.web.routes.antigravity_desktop_bridge_ready', return_value=False), \
                    patch('tatai.web.routes.antigravity_launch.resolve_agy', return_value=None):
                st_q_no_agy, q_body_no_agy = self.browser('GET', f'/api/sessions/{sid}/questions')
            self.assertEqual(st_q_no_agy, 200)
            self.assertFalse(q_body_no_agy['pending'][0]['can_continue_from_board'])

            # 4) With the App bridge offline, the answer dispatches CLI/ACP handoff,
            #    records answered_desktop_question_step, and clears desktop_awaiting_question.
            with patch.object(antigravity_handler, 'antigravity_desktop_bridge_ready', return_value=False), \
                    patch('tatai.web.handlers.antigravity.antigravity_launch.resolve_agy', return_value=None):
                st_no_agy, no_agy_body = self.browser('POST', f'/api/sessions/{sid}/questions', {
                    'question_id': 'desktop-1',
                    'turn_id': 'desktop-1',
                    'answers': {'q0': '(Recommended) 立即部署'},
                    'client_request_id': 'req_desktop_ans_no_agy',
                })
            self.assertEqual(st_no_agy, 503, no_agy_body)

            dispatched_cli = []
            dispatched_sidecar = []
            with patch.object(antigravity_handler, 'antigravity_desktop_bridge_ready', return_value=False), \
                    patch('tatai.web.handlers.antigravity.antigravity_launch.resolve_agy', return_value='/usr/local/bin/agy'), \
                    patch('tatai.web.handlers.antigravity.dispatch_antigravity_sidecar_followup',
                          side_effect=lambda *a, **kw: dispatched_sidecar.append((a, kw))), \
                    patch('tatai.web.handlers.antigravity.launch_antigravity_followup',
                          side_effect=lambda b, s, **kw: dispatched_cli.append((s, kw))):
                st_a, a_body = self.browser('POST', f'/api/sessions/{sid}/questions', {
                    'question_id': 'desktop-1',
                    'turn_id': 'desktop-1',
                    'answers': {'q0': '(Recommended) 立即部署'},
                    'client_request_id': 'req_desktop_ans_01',
                })
            self.assertEqual(st_a, 200, a_body)
            self.assertTrue(a_body.get('resolved'))
            self.assertEqual(dispatched_sidecar, [])
            self.assertEqual(len(dispatched_cli), 1)
            self.assertEqual(dispatched_cli[0][1]['prompt'].count('<tower-visual-guidance>'), 1)
            self.assertIn(prompts.visual_guidance_text(), dispatched_cli[0][1]['prompt'])
            self.assertIn('立即部署', dispatched_cli[0][1]['clean_prompt'])
            with self.board.lock:
                self.assertEqual(self.board.sessions[sid].get('answered_desktop_question_step'), 1)
                self.assertFalse(self.board.sessions[sid].get('desktop_awaiting_question'))

            # 5) After a Tower restart wipes board.followups, PreToolUse(ask_question) on a board-initiated turn
            #    STILL opens a live wait ticket (including when questions is JSON-string encoded)!
            with self.board.lock:
                self.board.followups.clear()
                self.board.sessions[sid].pop('board_driven_turn', None)
            res_hook = self.hook('PreToolUse', transcriptPath=str(tpath), toolCall={'name': 'ask_question', 'args': {'questions': q_payload}})
            self.assertIsNotNone(res_hook.get('wait'), 'board-initiated turn must hold ask_question even after restart')
            self.assertEqual(res_hook['wait']['kind'], 'question')

    def test_last_turn_is_board_followup_recognizes_app_bridge_system_message(self):
        gemini_home = self.root / 'gemini'
        tpath = gemini_home / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs' / 'transcript.jsonl'
        tpath.parent.mkdir(parents=True, exist_ok=True)
        q_payload = json.dumps([{
            'question': '是否部署线上？',
            'options': ['(Recommended) 立即部署', '暂不部署'],
            'is_multi_select': False,
        }], ensure_ascii=False)

        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_home):
            self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))
            sid = session_hosts.canonical('antigravity', self.native)

            # App-bridge follow-up arrives via `agentapi send-message` as a SYSTEM_MESSAGE,
            # followed by an unrelated background-task SYSTEM_MESSAGE.
            records = [
                {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                 'content': '早期桌面端用户输入'},
                {'step_index': 1, 'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM', 'status': 'DONE',
                 'content': '【看板追问】\n<session-board-request>req_app_bridge_01</session-board-request>\n帮我验证回放'},
                {'step_index': 2, 'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM', 'status': 'DONE',
                 'content': '[Background Task Completed] build finished'},
                {'step_index': 3, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                 'content': '回放完成'},
            ]
            tpath.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in records) + '\n', encoding='utf-8')
            self.assertTrue(antigravity_sessions.last_turn_is_board_followup(tpath))

            # Even after a Tower restart clears in-memory followups and board_driven_turn,
            # PreToolUse(ask_question) MUST hold a live board wait ticket instead of allowing a desktop modal.
            with self.board.lock:
                self.board.followups.clear()
                self.board.sessions[sid].pop('board_driven_turn', None)
            res_hook = self.hook('PreToolUse', transcriptPath=str(tpath), toolCall={'name': 'ask_question', 'args': {'questions': q_payload}})
            self.assertIsNotNone(res_hook.get('wait'), 'SYSTEM_MESSAGE board follow-up must hold ask_question on the board')
            self.assertEqual(res_hook['wait']['kind'], 'question')

            # Once a plain desktop USER_INPUT arrives later, last_turn_is_board_followup flips back to False.
            records.append({'step_index': 4, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE', 'content': '我在桌面端继续问你'})
            tpath.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in records) + '\n', encoding='utf-8')
            self.assertFalse(antigravity_sessions.last_turn_is_board_followup(tpath))

    def test_regular_followup_bypasses_app_sidecar_when_desktop_question_pending(self):
        gemini_home = self.root / 'gemini'
        tpath = gemini_home / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs' / 'transcript.jsonl'
        tpath.parent.mkdir(parents=True, exist_ok=True)
        antigravity_state.set_antigravity_transport_mode('app', self.data)
        q_payload = json.dumps([{
            'question': '继续部署吗？',
            'options': ['(Recommended) 部署', '取消'],
            'is_multi_select': False,
        }], ensure_ascii=False)

        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_home):
            self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))
            sid = session_hosts.canonical('antigravity', self.native)
            records = [
                {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE', 'content': '检查发布状态'},
                {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                 'content': '请确认', 'tool_calls': [{'name': 'ask_question', 'args': {'questions': q_payload}}]},
            ]
            tpath.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in records) + '\n', encoding='utf-8')
            with self.board.lock:
                self.board.antigravity_transcripts[sid] = tpath
                self.board.sessions[sid]['status'] = 'running'
                self.board.sessions[sid]['desktop_awaiting_question'] = True

            # Without `agy` CLI, regular follow-up must return 409 instead of silently queueing behind desktop modal.
            with patch.object(antigravity_app, 'direct_bridge_available', return_value=True), \
                    patch('tatai.web.handlers.followups.direct_bridge_available', return_value=True), \
                    patch('tatai.web.handlers.followups.antigravity_launch.resolve_agy', return_value=None):
                st_err, err_body = self.browser('POST', f'/api/sessions/{sid}/followup', {
                    'prompt': '立即部署线上服务',
                    'client_request_id': 'req_bypass_no_agy_01',
                })
            self.assertEqual(st_err, 409, err_body)

            # With `agy` CLI available, regular follow-up automatically bypasses App sidecar and uses CLI/ACP handoff.
            dispatched_cli = []
            dispatched_sidecar = []
            with patch.object(antigravity_app, 'direct_bridge_available', return_value=True), \
                    patch('tatai.web.handlers.followups.direct_bridge_available', return_value=True), \
                    patch('tatai.web.handlers.followups.antigravity_launch.resolve_agy', return_value='/usr/local/bin/agy'), \
                    patch('tatai.web.handlers.followups.start_direct_antigravity_send',
                          side_effect=lambda *a, **kw: dispatched_sidecar.append((a, kw))), \
                    patch('tatai.core.dispatch.launch_antigravity_followup',
                          side_effect=lambda b, s, **kw: dispatched_cli.append((s, kw))):
                st_ok, ok_body = self.browser('POST', f'/api/sessions/{sid}/followup', {
                    'prompt': '立即部署线上服务',
                    'client_request_id': 'req_bypass_ok_01',
                })
            self.assertIn(st_ok, (200, 202), ok_body)
            self.assertEqual(dispatched_sidecar, [], 'must bypass agentapi send-message when desktop ask_question is pending')
            self.assertEqual(len(dispatched_cli), 1)
            self.assertEqual(dispatched_cli[0][1]['clean_prompt'], '立即部署线上服务')
            with self.board.lock:
                self.assertEqual(self.board.sessions[sid].get('answered_desktop_question_step'), 1)
                self.assertFalse(self.board.sessions[sid].get('desktop_awaiting_question'))

    def test_sync_keeps_answered_desktop_question_suppressed_while_root_transcript_frozen(self):
        from tatai.hosts.antigravity.watch import sync_antigravity_sessions
        from tatai.web import routes as web_routes

        gemini_home = self.root / 'gemini'
        tpath = gemini_home / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs' / 'transcript.jsonl'
        tpath.parent.mkdir(parents=True, exist_ok=True)
        q_payload = json.dumps([{
            'question': '是否部署？',
            'options': ['是', '否'],
            'is_multi_select': False,
        }], ensure_ascii=False)
        records = [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE', 'content': '测试'},
            {'step_index': 1, 'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
             'content': '请确认', 'tool_calls': [{'name': 'ask_question', 'args': {'questions': q_payload}}]},
        ]
        tpath.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in records) + '\n', encoding='utf-8')
        sid = session_hosts.canonical('antigravity', self.native)

        with self.board.lock:
            self.board.antigravity_transcripts[sid] = tpath
            self.board.sessions[sid] = {
                'session_id': sid,
                'provider': 'antigravity',
                'native_session_id': self.native,
                'cwd': str(self.workspace),
                'status': 'running',
                'answered_desktop_question_step': 1,
                'updated_at': time.time() - 60,
                'last_activity_at': time.time() - 60,
            }

        def _scan_item(*, running=False, idle=False, turn_started_at=None):
            return ([{
                'native_session_id': self.native,
                'cwd': str(self.workspace),
                'title': '测试',
                'transcript_path': str(tpath),
                'running': running,
                'idle': idle,
                'turn_started_at': turn_started_at,
                'updated_at': time.time() - 60,
            }], set())

        # 1) Root still running at step 1 -> desktop_awaiting_question stays False, answered step retained
        with patch.object(antigravity_sessions, 'discover_sessions', return_value=_scan_item(running=True)):
            sync_antigravity_sessions(self.board, gemini_home=gemini_home)
        with self.board.lock:
            self.assertFalse(self.board.sessions[sid].get('desktop_awaiting_question'))
            self.assertEqual(self.board.sessions[sid].get('answered_desktop_question_step'), 1)

        # 2) Root flips to idle/completed while transcript still frozen at step 1 -> answered step MUST be retained
        with patch.object(antigravity_sessions, 'discover_sessions', return_value=_scan_item(idle=True)):
            sync_antigravity_sessions(self.board, gemini_home=gemini_home)
        with self.board.lock:
            self.assertEqual(self.board.sessions[sid].get('status'), 'completed')
            self.assertEqual(self.board.sessions[sid].get('answered_desktop_question_step'), 1)

        # 3) A new turn starts while the transcript is still frozen at the answered question.
        started_at = self.board.sessions[sid]['completed_at'] + 1
        with patch.object(antigravity_sessions, 'discover_sessions',
                          return_value=_scan_item(running=True, turn_started_at=started_at)):
            sync_antigravity_sessions(self.board, gemini_home=gemini_home)
        with self.board.lock:
            self.assertEqual(self.board.sessions[sid].get('status'), 'running')
            self.assertFalse(self.board.sessions[sid].get('desktop_awaiting_question'))

        # 4) Even without answered_desktop_question_step, an active CLI bridge suppresses desktop question
        class _FakeCliRunner:
            def is_running(self):
                return True
        with self.board.lock:
            self.board.sessions[sid].pop('answered_desktop_question_step', None)
            self.board.sessions[sid]['desktop_awaiting_question'] = True
            self.board.followups[sid] = {'status': 'running', 'bridge': _FakeCliRunner()}
        with patch('tatai.web.routes._is_cli_runner', return_value=True):
            with patch.object(antigravity_sessions, 'discover_sessions', return_value=_scan_item(running=True)):
                sync_antigravity_sessions(self.board, gemini_home=gemini_home)
            with self.board.lock:
                self.assertFalse(self.board.sessions[sid].get('desktop_awaiting_question'))
                snap = dict(self.board.sessions[sid])
            self.assertIsNone(web_routes._antigravity_pending_desktop_question(self.board, sid, snap, tpath))

        # 5) Once desktop user answers on desktop and root transcript moves past step 1, answered step clears
        with self.board.lock:
            self.board.followups.pop(sid, None)
            self.board.sessions[sid]['answered_desktop_question_step'] = 1
        records.append({'step_index': 2, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE', 'content': '已在桌面端作答'})
        tpath.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in records) + '\n', encoding='utf-8')
        with patch.object(antigravity_sessions, 'discover_sessions', return_value=_scan_item(running=True)):
            sync_antigravity_sessions(self.board, gemini_home=gemini_home)
        with self.board.lock:
            self.assertNotIn('answered_desktop_question_step', self.board.sessions[sid])

    def test_resolve_agy_finds_gemini_app_helper(self):
        import antigravity_launch
        fake_home = self.root / 'home'
        fake_home.mkdir(parents=True, exist_ok=True)
        gemini_helper = self.root / 'Gemini.app' / 'Contents' / 'Helpers' / 'agy'
        gemini_helper.parent.mkdir(parents=True, exist_ok=True)
        gemini_helper.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        gemini_helper.chmod(0o755)
        missing_usr_local = self.root / 'missing-usr-local-agy'

        with patch.object(antigravity_launch.shutil, 'which', return_value=None), \
                patch.object(antigravity_launch.Path, 'home', return_value=fake_home), \
                patch.object(antigravity_launch, 'APP_AGY_CANDIDATES', (gemini_helper,)), \
                patch.object(
                    antigravity_launch,
                    '_agy_candidates',
                    return_value=(fake_home / '.local/bin/agy', missing_usr_local, gemini_helper),
                ):
            self.assertEqual(antigravity_launch.resolve_agy(), str(gemini_helper))

        # Also verify the real _agy_candidates() includes Gemini.app and Antigravity.app helpers
        with patch.object(antigravity_launch.Path, 'home', return_value=fake_home):
            cands = [str(p) for p in antigravity_launch._agy_candidates()]
        self.assertIn('/Applications/Gemini.app/Contents/Helpers/agy', cands)
        self.assertIn(str(fake_home / 'Applications/Gemini.app/Contents/Helpers/agy'), cands)
        self.assertIn('/Applications/Antigravity.app/Contents/Resources/app/bin/agy', cands)

    def test_pre_tool_use_ask_question_falls_back_to_find_transcript_after_restart(self):
        gemini_home = self.root / 'gemini'
        tpath = gemini_home / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs' / 'transcript.jsonl'
        tpath.parent.mkdir(parents=True, exist_ok=True)
        records = [
            {
                'step_index': 0,
                'type': 'USER_INPUT',
                'source': 'USER_EXPLICIT',
                'status': 'DONE',
                'content': '【看板追问】\n<session-board-request>launch_restart_01</session-board-request>\n帮我处理这个问题',
            },
        ]
        tpath.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in records) + '\n', encoding='utf-8')
        q_payload = json.dumps([{
            'question': '是否继续？',
            'options': ['(Recommended) 继续', '暂停'],
            'is_multi_select': False,
        }], ensure_ascii=False)

        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_home):
            self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))
            sid = session_hosts.canonical('antigravity', self.native)
            # Simulate Tower restart: in-memory followups, transcript cache, and board_driven_turn are gone,
            # and the replayed PreToolUse hook event carries neither transcriptPath nor raw_last_user_input.
            with self.board.lock:
                self.board.followups.clear()
                self.board.antigravity_transcripts.pop(sid, None)
                self.board.sessions[sid].pop('board_driven_turn', None)
            res_hook = self.hook(
                'PreToolUse',
                toolCall={'name': 'ask_question', 'args': {'questions': q_payload}},
            )
            self.assertIsNotNone(
                res_hook.get('wait'),
                'PreToolUse(ask_question) without transcriptPath must still detect board turn via find_transcript',
            )
            self.assertEqual(res_hook['wait']['kind'], 'question')

    def test_force_stop_denies_pending_question_wait_instead_of_releasing_desktop_popup(self):
        gemini_home = self.root / 'gemini'
        tpath = gemini_home / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs' / 'transcript.jsonl'
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text(json.dumps({
            'step_index': 0,
            'type': 'USER_INPUT',
            'source': 'USER_EXPLICIT',
            'status': 'DONE',
            'content': '【看板追问】\n<session-board-request>launch_stop_01</session-board-request>\n帮我排查',
        }, ensure_ascii=False) + '\n', encoding='utf-8')
        q_payload = json.dumps([{
            'question': '确认执行？',
            'options': ['(Recommended) 执行', '取消'],
            'is_multi_select': False,
        }], ensure_ascii=False)

        with patch.object(antigravity_sessions, 'GEMINI_HOME', gemini_home):
            self.hook('PreInvocation', invocationNum=1, transcriptPath=str(tpath))
            sid = session_hosts.canonical('antigravity', self.native)
            res_hook = self.hook(
                'PreToolUse',
                transcriptPath=str(tpath),
                toolCall={'name': 'ask_question', 'args': {'questions': q_payload}},
            )
            wait = res_hook.get('wait') or {}
            ticket_id = wait.get('ticket')
            self.assertTrue(ticket_id)

            with patch.object(antigravity_handler, 'cancel_antigravity_invocation', return_value=True):
                st, body = self.browser('POST', f'/api/sessions/{sid}/interrupt', {'force': True})
            self.assertEqual(st, 200, body)

            # Pending question card disappears from the board immediately
            waits = antigravity_state.antigravity_waits(self.board)
            self.assertEqual(waits.pending(sid, 'question'), [])

            # Polling the wait ticket via HTTP delivers an explicit deny decision rather than done/None (which falls back to allow)
            polled = self.poll_wait(ticket_id)
            self.assertIsNotNone(polled)
            self.assertTrue(polled.get('done'))
            output = polled.get('output')
            self.assertIsInstance(output, dict)
            self.assertEqual(output.get('decision'), 'deny')
            self.assertEqual(output.get('reason'), antigravity_handler.CLAUDE_STOP_REASON)
            self.assertNotIn('已回答', output.get('reason') or '')


if __name__ == '__main__':
    unittest.main()


class WorktreeAuditLoggingTests(unittest.TestCase):
    def test_denials_preserve_diagnostics_and_redact_commands(self):
        from types import SimpleNamespace
        for source, command in (
            ('worktree_deploy_guard', 'TOKEN=secret ./scripts/deploy.sh'),
            ('worktree_tool_guard', 'echo x && curl --token private https://example.test'),
            ('review_guard', 'curl -H "Authorization: Bearer confidential" https://example.test'),
            ('permission', 'PASSWORD="hidden value" echo x'),
        ):
            event = {'session_id': 's', 'native_session_id': 'n', 'hook_parent_pid': 42,
                     'tool_name': 'run_command', 'tool_input': {'CommandLine': command},
                     '_worktree_overwrite_diagnostic': {'hub': {}, 'reason': 'supported'}}
            with self.subTest(source=source):
                if source in {'worktree_deploy_guard', 'worktree_tool_guard'}:
                    handler = SimpleNamespace(server=object(), _antigravity_worktree_released=lambda *a: False)
                    record = {'repo_root': '/repo', 'worktree_path': '/isolated'}
                    verdict = {'allow': False, 'reason': 'rejected\ncommand'}
                    with patch.object(antigravity_handler, 'is_operator_worktree_exempt', return_value=False), \
                         patch.object(antigravity_handler, 'check_worktree_deploy_guard',
                                      return_value=verdict if source == 'worktree_deploy_guard' else None), \
                         patch.object(antigravity_handler, 'bound_worktree', return_value=record), \
                         patch.object(antigravity_handler, 'evaluate_antigravity_tool_call', return_value=verdict):
                        event['hook_event_name'] = 'PreToolUse'
                        output = antigravity_handler.AntigravityHandlers._worktree_tool_denial(handler, event, 's')
                else:
                    antigravity_handler._set_worktree_audit_source(event, source)
                    output = {'decision': 'deny', 'reason': 'rejected\ncommand'}
                with self.assertLogs(antigravity_handler.__name__, level='WARNING') as logs:
                    antigravity_handler._log_worktree_overwrite_outcome(event['_worktree_overwrite_audit'], output)
                audit = json.loads(logs.records[0].getMessage().split(' ', 1)[1])
                self.assertEqual(audit['guard_source'], source)
                self.assertEqual(audit['tool_name'], 'run_command')
                self.assertEqual(audit['deny_reason'], 'rejected command')
                self.assertEqual(audit['reason'], 'supported')
                self.assertEqual(audit['result'], 'deny')
                self.assertIn('[REDACTED]', audit['command_preview'])
                for secret in ('secret', 'private', 'confidential', 'hidden value'):
                    self.assertNotIn(secret, audit['command_preview'])
                self.assertLessEqual(len(audit['command_preview']), 160)

    def test_allow_and_overwrite_keep_original_fields(self):
        audit = {'session_id': 's', 'native_session_id': 'n', 'hook_parent_pid': 42,
                 'hub': {}, 'reason': 'supported', '_tool_name': 'run_command', '_command_preview': 'pwd'}
        for output, result in (({'decision': 'allow'}, 'allow'),
                               ({'decision': 'allow', 'overwrite': {'CommandLine': 'pwd'}}, 'overwrite')):
            with self.assertLogs(antigravity_handler.__name__, level='WARNING') as logs:
                antigravity_handler._log_worktree_overwrite_outcome(audit, output)
            self.assertEqual(json.loads(logs.records[0].getMessage().split(' ', 1)[1]),
                             {key: value for key, value in audit.items() if not key.startswith('_')} | {'result': result})
