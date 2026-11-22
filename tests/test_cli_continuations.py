"""Unit tests for unified CLI continuation store, handoff builder, segment splicer, and Codex return-to-App hook sync."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import board_hook_dispatch
import cli_continuations as cont
import confirmation_gate
import session_hosts
from tatai.web.handlers import followups as followup_handlers


class CliContinuationsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        for target, attr, val in [
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            (confirmation_gate, 'DATA_DIR', self.data),
            (confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            (confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            (confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_read_queries_never_create_database_file_when_absent(self):
        sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
        self.assertIsNone(cont.get(sid))
        self.assertEqual(cont.all_child_ids(), set())
        self.assertIsNone(cont.root_for_child(sid, 'codex'))
        self.assertEqual(cont.active_native_id(sid, sid), sid)
        self.assertIsNone(cont.peek_unsynced_for_app(sid))
        self.assertIsNone(cont.consume_unsynced_for_app(sid))
        self.assertFalse(session_hosts.DB.exists())

    def test_bind_child_lookup_and_antigravity_delta_segments_splice_cleanly(self):
        root_native = '11111111-1111-4111-8111-111111111111'
        child_native = '22222222-2222-4222-8222-222222222222'
        root_sid = session_hosts.register('antigravity', root_native, '/work/app')
        child_sid = session_hosts.canonical('antigravity', child_native)
        cont.bind_child(
            root_sid, 'antigravity', child_native, fork_msg_count=0, app_anchor_count=2, mode='handoff', cwd='/work/app'
        )
        self.assertEqual(cont.root_for_child(child_sid), root_sid)
        self.assertEqual(cont.root_for_child(child_native, 'antigravity'), root_sid)
        self.assertIn(child_sid, cont.all_child_ids())
        self.assertEqual(cont.active_native_id(root_sid, root_native), child_native)

        # User returns to Desktop App (App grows from 2 -> 4 messages), then follows up again on same child CLI session
        cont.record_delta_segment(root_sid, 'antigravity', child_native, current_child_msg_count=2, new_app_count=4)
        state = cont.get(root_sid)
        self.assertEqual(len(state['cli_chain']), 2)
        self.assertEqual(state['cli_chain'][0]['child_end_msg'], 2)
        self.assertEqual(state['cli_chain'][1]['fork_msg_count'], 2)
        self.assertEqual(state['cli_chain'][1]['app_anchor_count'], 4)

        root_msgs = [
            {'role': 'user', 'text': 'App Q1'},
            {'role': 'assistant', 'text': 'App A1'},
            {'role': 'user', 'text': 'App Q2'},
            {'role': 'assistant', 'text': 'App A2'},
        ]
        child_msgs = [
            {'role': 'user', 'text': 'CLI Q1'},
            {'role': 'assistant', 'text': 'CLI A1'},
            {'role': 'user', 'text': 'CLI Q2'},
            {'role': 'assistant', 'text': 'CLI A2'},
        ]
        merged = cont.splice_segments(
            root_msgs,
            [
                (seg, child_msgs[seg['fork_msg_count']:seg['child_end_msg']] if isinstance(seg.get('child_end_msg'), int) else child_msgs[seg['fork_msg_count']:])
                for seg in state['cli_chain']
            ],
        )
        self.assertEqual(
            [(m['role'], m['text'], bool(m.get('via_cli'))) for m in merged],
            [
                ('user', 'App Q1', False),
                ('assistant', 'App A1', False),
                ('user', 'CLI Q1', True),
                ('assistant', 'CLI A1', True),
                ('user', 'App Q2', False),
                ('assistant', 'App A2', False),
                ('user', 'CLI Q2', True),
                ('assistant', 'CLI A2', True),
            ],
        )

    def test_handoff_pack_builder_and_envelope_stripping(self):
        root_sid = '33333333-3333-4333-8333-333333333333'
        transcript_path = self.data / 'transcript_full.jsonl'
        transcript_path.write_text('{}\n', encoding='utf-8')
        history = [
            {'role': 'user', 'text': f'第 {i} 轮提问'} if i % 2 == 0 else {'role': 'assistant', 'text': f'第 {i} 轮回答'}
            for i in range(10)
        ]
        inline, handoff_file = cont.build_antigravity_handoff(
            root_sid,
            cwd='/work/proj',
            root_transcript_path=transcript_path,
            root_messages=history,
            data_dir=self.data,
        )
        self.assertTrue(handoff_file.is_file())
        self.assertIn(str(transcript_path), handoff_file.read_text(encoding='utf-8'))
        self.assertIn('/work/proj', inline)

        wrapped = cont.wrap_with_handoff(inline, '请继续完成重构')
        self.assertIn('<session-board-context-handoff>', wrapped)
        self.assertEqual(cont.strip_handoff(wrapped), '请继续完成重构')

    def test_codex_return_to_app_hook_injects_cli_delta_once_and_ignores_cli_runner(self):
        root_sid = '44444444-4444-4444-8444-444444444444'
        child_sid = '55555555-5555-4555-8555-555555555555'
        cont.bind_child(root_sid, 'codex', child_sid, fork_msg_count=2, app_anchor_count=2, mode='fork')
        cont.record_completed_cli_turn(
            root_sid, 'codex', prompt='修复并发锁', summary='已改为可重入锁并通过全部测试。', cli_id=child_sid
        )

        # CLI runner's own UserPromptSubmit or child thread UserPromptSubmit must NOT consume the App delta
        self.assertIsNone(board_hook_dispatch.dispatch({
            'session_id': root_sid, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 't1', 'prompt': 'x', 'cli_runner': True,
        }))
        self.assertIsNone(board_hook_dispatch.dispatch({
            'session_id': child_sid, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 't2', 'prompt': 'x',
        }))
        self.assertIsNotNone(cont.peek_unsynced_for_app(root_sid))

        # Root Codex Desktop App UserPromptSubmit consumes and injects additionalContext once
        out = board_hook_dispatch.dispatch({
            'session_id': root_sid, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 't3', 'prompt': '继续写文档',
        })
        self.assertIn('修复并发锁', out['hookSpecificOutput']['additionalContext'])
        self.assertIn('已改为可重入锁', out['hookSpecificOutput']['additionalContext'])

        # Subsequent Desktop App prompt gets None
        self.assertIsNone(board_hook_dispatch.dispatch({
            'session_id': root_sid, 'hook_event_name': 'UserPromptSubmit', 'turn_id': 't4', 'prompt': '下一步',
        }))

    def test_bind_child_upgrades_hook_placeholder_in_place_without_duplicate(self):
        root_sid = 'antigravity:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        child_id = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        cont.bind_child(root_sid, 'antigravity', child_id, fork_msg_count=0, app_anchor_count=0, mode='hook')
        updated = cont.bind_child(root_sid, 'antigravity', child_id, fork_msg_count=0, app_anchor_count=4, mode='handoff')
        self.assertEqual(len(updated['cli_chain']), 1)
        self.assertEqual(updated['cli_chain'][0]['app_anchor_count'], 4)
        self.assertEqual(updated['cli_chain'][0]['mode'], 'handoff')

    def test_codex_fork_unread_preserved_and_confirmation_keeps_images(self):
        import confirmation_gate
        import json
        import server
        from tatai import paths
        from tatai.core import board as core_board
        from tatai.core import transcript_cache
        from tatai.hosts.codex import watch as codex_watch
        from tatai.web import handler as web_handler
        import threading
        import time
        from unittest.mock import patch

        self.assertIs(type(threading.RLock()), type(transcript_cache._transcript_lock(type('B', (), {})())))

        # Verify Board.__init__ uses RLock and refresh_display_metadata preserves forked Codex unread flag
        codex_sid = '66666666-6666-4666-8666-666666666666'
        global_state = self.data / 'global-state.json'
        global_state.write_text(json.dumps({
            'electron-thread-read-state-v1': {
                'legacyMigration': {'identityKey': 'u1'},
                'unreadByIdentity': {'u1': {'local:default': []}},
            }
        }), encoding='utf-8')
        with patch.object(paths, 'DATA_DIR', self.data), \
                patch.object(paths, 'GLOBAL_STATE', global_state), \
                patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'), \
                patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'), \
                patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'), \
                patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'), \
                patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'), \
                patch.object(confirmation_gate, 'DATA_DIR', self.data), \
                patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'), \
                patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'), \
                patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'):
            board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.addCleanup(board.server_close)
            self.assertIs(type(board.transcript_lock), type(threading.RLock()))

            board.sessions[codex_sid] = {
                'session_id': codex_sid,
                'provider': 'codex',
                'status': 'completed',
                'app_unread': True,
                'last_event': 'browser_followup',
                'last_activity_at': 200.0,
                'created_at': time.time(),
                'observed_by_board': True,
            }
            board.read_markers[codex_sid] = 100.0

            class StopLoop(Exception):
                pass

            with patch.object(codex_watch, 'query_app_server', return_value=[{'thread': {'name': 'Forked Task', 'cwd': str(self.data)}}]), \
                    patch.object(time, 'sleep', side_effect=StopLoop):
                with self.assertRaises(StopLoop):
                    codex_watch.refresh_display_metadata(board)
            self.assertTrue(board.sessions[codex_sid]['app_unread'])

            # Once marked read past last_activity_at, refresh_display_metadata clears app_unread
            board.read_markers[codex_sid] = 250.0
            with patch.object(codex_watch, 'query_app_server', return_value=[{'thread': {'name': 'Forked Task', 'cwd': str(self.data)}}]), \
                    patch.object(time, 'sleep', side_effect=StopLoop):
                with self.assertRaises(StopLoop):
                    codex_watch.refresh_display_metadata(board)
            self.assertFalse(board.sessions[codex_sid]['app_unread'])

            # Verify handle_confirmation_resolve forwards saved image_paths to launch_cli_followup_spec
            claude_native = '77777777-7777-4777-8777-777777777777'
            claude_sid = session_hosts.register('claude', claude_native, str(self.data))
            img_path = self.data / 'uploads' / claude_sid / 'shot.png'
            img_path.parent.mkdir(parents=True, exist_ok=True)
            img_path.write_bytes(b'\x89PNG\r\n\x1a\n')
            board.sessions[claude_sid] = {
                'session_id': claude_sid,
                'provider': 'claude',
                'native_session_id': claude_native,
                'cwd': str(self.data),
                'status': 'completed',
                'observed_by_board': True,
            }
            confirmation_gate.set_enabled(claude_sid, True)
            confirmation_gate.begin_board_request(claude_sid, '结合截图修改按钮')
            confirmation_gate.bind_board_turn(claude_sid, 'turn-restate-1')
            confirmation_gate.finish_board_restatement(claude_sid)
            board.followups[claude_sid] = {
                'provider': 'claude',
                'status': 'completed',
                'confirmation_stage': 'restating',
                'confirmation_pending': True,
                'original_prompt': '结合截图修改按钮',
                'model': 'sonnet',
                'effort': 'high',
                'image_paths': [str(img_path)],
            }
            captured_specs = []
            handler = web_handler.Handler.__new__(web_handler.Handler)
            handler.server = board
            handler.read_browser_json = lambda _limit: {'decision': 'confirm'}
            responses = []
            handler.send_json = lambda code, body: responses.append((code, body))
            with patch.object(followup_handlers, 'launch_cli_followup_spec', side_effect=lambda _b, _s, spec: captured_specs.append(spec)):
                handler.handle_confirmation_resolve(claude_sid)
            self.assertEqual(responses[-1][0], 202)
            self.assertEqual(len(captured_specs), 1)
            self.assertEqual(captured_specs[0]['image_paths'], [img_path])
            self.assertEqual(captured_specs[0]['model'], 'sonnet')
            self.assertEqual(captured_specs[0]['effort'], 'high')


if __name__ == '__main__':
    unittest.main()
