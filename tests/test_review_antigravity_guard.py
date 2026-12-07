"""Unit and HTTP integration tests for Antigravity PreToolUse review guard."""
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_sessions
import antigravity_statusline
import claude_statusline
import confirmation_gate
import session_hosts
from tatai import paths
from tatai.core import archive_bridge, board as core_board, hook_bridge, review_guard, teams
from tatai.hosts.antigravity import app as antigravity_app, state as antigravity_state
from tatai.web import handler as web_handler
from tatai.web.handlers import antigravity as antigravity_handler


PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)


class AntigravityReviewGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.gemini_home = self.root / 'gemini'
        self.gemini_home.mkdir()
        self.root_sid = '11111111-1111-4111-8111-111111111111'
        self.worker_native = '22222222-2222-4222-8222-222222222222'
        self.subagent_native = '33333333-3333-4333-8333-333333333333'
        self.launch_id = '44444444-4444-4444-8444-444444444444'

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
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
            patch.object(antigravity_sessions, 'GEMINI_HOME', self.gemini_home),
            patch.object(antigravity_handler.antigravity_sessions, 'GEMINI_HOME', self.gemini_home),
            patch.object(antigravity_handler.antigravity_sessions, 'find_transcript', return_value=None),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(antigravity_app, 'schedule_hide_background_conversation'),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(hook_bridge, 'request_policy', return_value={}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        antigravity_state.set_antigravity_transport_mode('app', self.data)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        port_patch = patch.object(paths, 'PORT', self.port)
        port_patch.start()
        self.addCleanup(port_patch.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

        self.worker_sid = session_hosts.register('antigravity', self.worker_native, str(self.workspace))
        self.cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'tiered-dev')
        teams.enable_team_session(self.root_sid, self.cfg)

    def _post_hook(self, event_name, *, conversation_id=None, tool_name=None, tool_args=None, **extra):
        payload = {
            'hookEventName': event_name,
            'conversationId': conversation_id or self.worker_native,
            'workspacePaths': [str(self.workspace)],
            'cwd': str(self.workspace),
            'modelName': 'gemini-4-pro',
            **extra,
        }
        if tool_name is not None:
            payload['toolCall'] = {'name': tool_name, 'args': tool_args or {}}
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(
                'POST',
                '/internal/antigravity-hooks',
                json.dumps(payload).encode(),
                {'Content-Type': 'application/json', 'X-Board-Token': self.board.token},
            )
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 200, body)
            return body
        finally:
            conn.close()

    def _register_cold_launch(self, *, action_mode='review', role_id='2-2#review', scope=None):
        with self.board.lock:
            antigravity_state.antigravity_launches(self.board)[self.launch_id] = {
                'session_id': self.worker_sid,
                'cwd': str(self.workspace),
                'is_team_worker': True,
                'team_root_session_id': self.root_sid,
                'team_role_id': role_id,
                'team_action_mode': action_mode,
                **({'team_review_scope': scope} if scope is not None else {}),
            }

    def test_cold_review_worker_blocks_skill_read_and_writes_but_allows_repo_and_git(self):
        self._register_cold_launch(action_mode='review', scope=['src/app.py'])

        skill_res = self._post_hook(
            'PreToolUse',
            launchId=self.launch_id,
            tool_name='read_file',
            tool_args={'path': '~/.agents/skills/lark-drive/SKILL.md'},
        )
        self.assertEqual(skill_res['output']['decision'], 'deny')
        self.assertEqual(skill_res['output']['reason'], review_guard._REASON_SKILL_MANUAL_BLOCKED)

        # Also works without launchId in subsequent hook turns (matched via session_id).
        for tool_name, args in (
            ('write_file', {'path': str(self.workspace / 'src/app.py'), 'content': 'x'}),
            ('edit_file', {'path': str(self.workspace / 'src/app.py'), 'target': 'a', 'replacement': 'b'}),
            ('write_to_file', {'TargetFile': str(self.workspace / 'src/app.py')}),
        ):
            with self.subTest(tool=tool_name):
                res = self._post_hook('PreToolUse', tool_name=tool_name, tool_args=args)
                self.assertEqual(res['output']['decision'], 'deny')
                self.assertEqual(res['output']['reason'], review_guard._REASON_WRITE_TOOL_BLOCKED)

        read_repo = self._post_hook(
            'PreToolUse',
            launchId=self.launch_id,
            tool_name='read_file',
            tool_args={'path': str(self.workspace / 'src/app.py')},
        )
        self.assertEqual(read_repo['output']['decision'], 'allow')

        git_diff = self._post_hook(
            'PreToolUse',
            launchId=self.launch_id,
            tool_name='run_command',
            tool_args={'CommandLine': 'git diff HEAD~1'},
        )
        self.assertEqual(git_diff['output']['decision'], 'allow')

        unittest_cmd = self._post_hook(
            'PreToolUse',
            launchId=self.launch_id,
            tool_name='run_command',
            tool_args={'CommandLine': 'python3 -m unittest tests/test_review_guard.py'},
        )
        self.assertEqual(unittest_cmd['output']['decision'], 'allow')

    def test_cold_review_worker_still_allows_board_uploaded_image_read(self):
        self._register_cold_launch(action_mode='review')
        upload_dir = paths.UPLOADS_DIR / self.launch_id
        upload_dir.mkdir(parents=True, exist_ok=True)
        img = upload_dir / 'img_0123456789abcdefghij.png'
        img.write_bytes(PNG_BYTES)

        res = self._post_hook(
            'PreToolUse',
            launchId=self.launch_id,
            tool_name='read_file',
            tool_args={'Path': str(img)},
        )
        self.assertEqual(res['output']['decision'], 'auto_approve')

    def test_warm_reused_review_worker_populates_action_mode_without_refiring_delegation(self):
        teams.bind_worker_session(self.root_sid, '2-2#review', self.worker_sid, 'antigravity', self.worker_native)
        with self.board.lock:
            antigravity_state.antigravity_launches(self.board)[self.launch_id] = {
                'session_id': self.worker_sid,
                'cwd': str(self.workspace),
                'is_team_worker': True,
                'team_root_session_id': self.root_sid,
                'team_role_id': '3-1',  # stale role_id to verify warm path does not clobber hook role metadata
                'team_archive_mode': 'read_only',
                'team_permission_mode': 'read_only',
                'team_action_mode': 'review',
                'team_review_scope': ['tatai/web/handlers/antigravity.py'],
            }

        seen_events = []
        orig_decide = antigravity_handler.AntigravityHandlers.antigravity_decide

        def spy_decide(handler_self, event):
            seen_events.append(dict(event))
            return orig_decide(handler_self, event)

        with patch.object(archive_bridge, 'notify_worker_delegation') as notify_mock, \
             patch.object(antigravity_handler.AntigravityHandlers, 'antigravity_decide', spy_decide):
            res = self._post_hook(
                'PreToolUse',
                launchId=self.launch_id,
                tool_name='run_command',
                tool_args={'CommandLine': 'cat ~/.gemini/antigravity/builtin/skills/lark-drive/SKILL.md'},
            )

        notify_mock.assert_not_called()
        self.assertEqual(res['output']['decision'], 'deny')
        self.assertEqual(res['output']['reason'], review_guard._REASON_SKILL_MANUAL_BLOCKED)
        self.assertEqual(len(seen_events), 1)
        self.assertEqual(seen_events[0].get('team_action_mode'), 'review')
        self.assertEqual(seen_events[0].get('team_review_scope'), ['tatai/web/handlers/antigravity.py'])
        self.assertNotIn('team_role_id', seen_events[0])
        self.assertNotIn('team_permission_mode', seen_events[0])

    def test_warm_review_worker_fallbacks_when_launch_info_missing(self):
        # 1. Fallback via workers dict role_id containing '#review' (including batch clone suffix).
        for role_id in ('2-2#review', '2-2#review#batch:1'):
            with self.subTest(role_id=role_id):
                native = '55555555-5555-4555-8555-555555555555' if role_id == '2-2#review' else '66666666-6666-4666-8666-666666666666'
                wsid = session_hosts.register('antigravity', native, str(self.workspace))
                teams.bind_worker_session(self.root_sid, role_id, wsid, 'antigravity', native)
                res = self._post_hook(
                    'PreToolUse',
                    conversation_id=native,
                    tool_name='run_command',
                    tool_args={'CommandLine': 'head -n 20 ~/.gemini/antigravity/builtin/skills/foo/SKILL.md'},
                )
                self.assertEqual(res['output']['decision'], 'deny')
                self.assertEqual(res['output']['reason'], review_guard._REASON_SKILL_MANUAL_BLOCKED)

        # 2. Fallback via active_roles slot action_mode='review' and scope_paths extraction.
        active_native = '77777777-7777-4777-8777-777777777777'
        active_wsid = session_hosts.register('antigravity', active_native, str(self.workspace))
        teams.bind_worker_session(self.root_sid, '2-2', active_wsid, 'antigravity', active_native)
        teams.update_team_state(
            self.root_sid,
            status='running',
            active_roles=[{
                'role_id': '2-2',
                'worker_sid': active_wsid,
                'action_mode': 'review',
                'scope_paths': ['src/module.py'],
            }],
        )
        res_write = self._post_hook(
            'PreToolUse',
            conversation_id=active_native,
            tool_name='edit_file',
            tool_args={'path': str(self.workspace / 'src/module.py')},
        )
        self.assertEqual(res_write['output']['decision'], 'deny')
        self.assertEqual(res_write['output']['reason'], review_guard._REASON_WRITE_TOOL_BLOCKED)

        dummy_handler = antigravity_handler.AntigravityHandlers.__new__(antigravity_handler.AntigravityHandlers)
        dummy_handler.server = self.board
        ctx = dummy_handler._resolve_review_guard_context({'session_id': active_wsid, 'cwd': str(self.workspace)})
        self.assertEqual(ctx, {'cwd': str(self.workspace), 'scope_paths': ['src/module.py']})

    def test_non_review_workers_and_normal_sessions_are_not_blocked(self):
        # 1. Team worker with team_action_mode='code' or 'research'.
        for mode in ('code', 'research'):
            with self.subTest(mode=mode):
                self._register_cold_launch(action_mode=mode, role_id=f'2-2#{mode}')
                res = self._post_hook(
                    'PreToolUse',
                    launchId=self.launch_id,
                    tool_name='read_file',
                    tool_args={'path': '~/.agents/skills/lark-drive/SKILL.md'},
                )
                self.assertEqual(res['output']['decision'], 'allow')

        # 2. Warm worker actively running action_mode='code' even if workers table has '#review'.
        code_native = '88888888-8888-4888-8888-888888888888'
        code_wsid = session_hosts.register('antigravity', code_native, str(self.workspace))
        teams.bind_worker_session(self.root_sid, '2-2#review', code_wsid, 'antigravity', code_native)
        teams.update_team_state(
            self.root_sid,
            status='running',
            active_roles=[{'role_id': '2-2', 'worker_sid': code_wsid, 'action_mode': 'code'}],
        )
        res_warm_code = self._post_hook(
            'PreToolUse',
            conversation_id=code_native,
            tool_name='read_file',
            tool_args={'path': '~/.agents/skills/lark-drive/SKILL.md'},
        )
        self.assertEqual(res_warm_code['output']['decision'], 'allow')

        # 3. Normal non-team session.
        normal_native = '99999999-9999-4999-8999-999999999999'
        res_normal = self._post_hook(
            'PreToolUse',
            conversation_id=normal_native,
            tool_name='read_file',
            tool_args={'path': '~/.agents/skills/lark-drive/SKILL.md'},
        )
        self.assertEqual(res_normal['output']['decision'], 'allow')

    def test_subagent_under_review_worker_blocks_skill_read_cold_and_warm(self):
        # Cold review parent via launch_info.
        self._register_cold_launch(action_mode='review')
        with patch.object(
            antigravity_handler.antigravity_sessions,
            'subagent_parent_info',
            return_value=(self.worker_native, 'explorer'),
        ):
            res_cold_sub = self._post_hook(
                'PreToolUse',
                conversation_id=self.subagent_native,
                tool_name='read_file',
                tool_args={'path': '~/.agents/skills/lark-drive/SKILL.md'},
            )
        self.assertEqual(res_cold_sub['output']['decision'], 'deny')
        self.assertEqual(res_cold_sub['output']['reason'], review_guard._REASON_SKILL_MANUAL_BLOCKED)

        # Warm/restarted review parent via teams fallback (launch_info absent).
        with self.board.lock:
            antigravity_state.antigravity_launches(self.board).clear()
        teams.bind_worker_session(self.root_sid, '2-2#review', self.worker_sid, 'antigravity', self.worker_native)
        with patch.object(
            antigravity_handler.antigravity_sessions,
            'subagent_parent_info',
            return_value=(self.worker_native, 'explorer'),
        ):
            res_warm_sub = self._post_hook(
                'PreToolUse',
                conversation_id=self.subagent_native,
                tool_name='read_file',
                tool_args={'path': '~/.agents/skills/lark-drive/SKILL.md'},
            )
        self.assertEqual(res_warm_sub['output']['decision'], 'deny')
        self.assertEqual(res_warm_sub['output']['reason'], review_guard._REASON_SKILL_MANUAL_BLOCKED)

        # Non-review parent's subagent is NOT blocked.
        code_native = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        code_wsid = session_hosts.register('antigravity', code_native, str(self.workspace))
        teams.bind_worker_session(self.root_sid, '2-2#code', code_wsid, 'antigravity', code_native)
        with patch.object(
            antigravity_handler.antigravity_sessions,
            'subagent_parent_info',
            return_value=(code_native, 'explorer'),
        ):
            res_code_sub = self._post_hook(
                'PreToolUse',
                conversation_id=self.subagent_native,
                tool_name='read_file',
                tool_args={'path': '~/.agents/skills/lark-drive/SKILL.md'},
            )
        self.assertEqual(res_code_sub['output']['decision'], 'allow')


if __name__ == '__main__':
    unittest.main()
