"""Unit tests for assistant `reply_source` ('app' vs 'cli') across all four hosts."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import antigravity_sessions
import claude_sessions
import cli_continuations
import server
import claude_statusline
from tatai.core import transcripts as core_transcripts
from tatai.core import prompts
from tatai import paths
import session_hosts


def write_jsonl(path, records, *, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 'a' if append else 'w'
    with path.open(mode, encoding='utf-8') as out:
        for record in records:
            out.write(json.dumps(record, ensure_ascii=False) + '\n')


class ReplySourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.gemini = self.root / '.gemini'
        self.claude_projects = self.root / '.claude' / 'projects'
        self.codex_sessions = self.root / '.codex' / 'sessions'
        for target, attr, val in [
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            (paths, 'DATA_DIR', self.data),
            (paths, 'SESSIONS_DIR', self.codex_sessions),
            (paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            (claude_statusline, 'trigger_background_sample', lambda *a, **k: False),
            (claude_sessions, 'PROJECTS_DIR', self.claude_projects),
            (antigravity_sessions, 'GEMINI_HOME', self.gemini),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        claude_sessions._paths.clear()
        antigravity_sessions._paths.clear()
        self.addCleanup(claude_sessions._paths.clear)
        self.addCleanup(antigravity_sessions._paths.clear)

    def make_board(self):
        return SimpleNamespace(
            lock=threading.RLock(),
            transcript_lock=threading.RLock(),
            sessions={},
            transcripts={},
            rollout_paths={},
            claude_transcripts={},
            antigravity_transcripts={},
        )

    def test_antigravity_app_ide_cli_dir_and_continuation(self):
        board = self.make_board()

        # 1. Desktop App root session + spliced CLI continuation + return to Desktop App
        app_native = '11111111-1111-4111-8111-111111111111'
        cli_child_native = '22222222-2222-4222-8222-222222222222'
        app_sid = session_hosts.register('antigravity', app_native, '/work/demo')
        app_path = self.gemini / 'antigravity' / 'brain' / app_native / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        child_path = self.gemini / 'antigravity-cli' / 'brain' / cli_child_native / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        write_jsonl(app_path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': '2026-11-20T10:00:00Z',
             'content': '<USER_REQUEST>\nApp 提问 1\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-20T10:00:02Z',
             'tool_calls': [{'name': 'read_file', 'args': {'Path': '"/work/demo/a.py"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-20T10:00:05Z',
             'content': 'App 回复 1'},
            {'step_index': 3, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': '2026-11-20T10:05:00Z',
             'content': '<USER_REQUEST>\nApp 提问 2\n</USER_REQUEST>'},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-20T10:05:05Z',
             'content': 'App 回复 2'},
        ])
        write_jsonl(child_path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': '2026-11-20T10:02:00Z',
             'content': '<USER_REQUEST>\nCLI 续写提问\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-20T10:02:02Z',
             'tool_calls': [{'name': 'run_command', 'args': {'toolSummary': '"Run tests"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-20T10:02:05Z',
             'content': 'CLI 续写回复'},
        ])
        cli_continuations.bind_child(
            app_sid, 'antigravity', cli_child_native, fork_msg_count=0, app_anchor_count=3, mode='handoff', cwd='/work/demo'
        )
        board.sessions[app_sid] = {
            'session_id': app_sid, 'provider': 'antigravity', 'native_session_id': app_native, 'status': 'completed',
        }
        board.antigravity_transcripts[app_sid] = str(app_path)

        data = core_transcripts.read_transcript(board, app_sid)
        msgs = data['messages']
        self.assertEqual(
            [(m['role'], m['phase'], m.get('reply_source'), m['text']) for m in msgs],
            [
                ('user', None, None, 'App 提问 1'),
                ('assistant', 'commentary', 'app', '调用 `read_file`：a.py'),
                ('assistant', 'final_answer', 'app', 'App 回复 1'),
                ('user', None, None, 'CLI 续写提问'),
                ('assistant', 'commentary', 'cli', '调用 `run_command`：Run tests'),
                ('assistant', 'final_answer', 'cli', 'CLI 续写回复'),
                ('user', None, None, 'App 提问 2'),
                ('assistant', 'final_answer', 'app', 'App 回复 2'),
            ],
        )

        # 2. Antigravity IDE directory -> 'app'
        ide_native = '33333333-3333-4333-8333-333333333333'
        ide_sid = session_hosts.register('antigravity', ide_native, '/work/demo')
        ide_path = self.gemini / 'antigravity-ide' / 'brain' / ide_native / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        write_jsonl(ide_path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': '2026-11-20T10:00:00Z',
             'content': 'IDE 提问'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-20T10:00:05Z',
             'content': 'IDE 回复'},
        ])
        board.sessions[ide_sid] = {
            'session_id': ide_sid, 'provider': 'antigravity', 'native_session_id': ide_native, 'status': 'completed',
        }
        ide_msgs = core_transcripts.read_transcript(board, ide_sid)['messages']
        self.assertEqual(ide_msgs[1]['reply_source'], 'app')

        # 3. Direct antigravity-cli directory (even without created_by_board or via_cli) -> 'cli'
        cli_native = '44444444-4444-4444-8444-444444444444'
        cli_sid = session_hosts.register('antigravity', cli_native, '/work/demo')
        cli_path = self.gemini / 'antigravity-cli' / 'brain' / cli_native / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        write_jsonl(cli_path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': '2026-11-20T10:00:00Z',
             'content': '终端 agy 提问'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-20T10:00:05Z',
             'content': '终端 agy 回复'},
        ])
        board.sessions[cli_sid] = {
            'session_id': cli_sid, 'provider': 'antigravity', 'native_session_id': cli_native, 'status': 'completed',
        }
        cli_msgs = core_transcripts.read_transcript(board, cli_sid)['messages']
        self.assertEqual(cli_msgs[1]['reply_source'], 'cli')
        self.assertFalse(cli_msgs[1]['via_cli'])

        # 4. Missing path fallback when item_path is None: created_by_board -> 'cli', else 'app'
        none_native = '44444444-4444-4444-8444-444444444445'
        none_sid = session_hosts.register('antigravity', none_native, '/work/demo')
        cli_continuations.bind_child(
            none_sid, 'antigravity', cli_native, fork_msg_count=0, app_anchor_count=0, mode='handoff', cwd='/work/demo'
        )
        board.sessions[none_sid] = {
            'session_id': none_sid, 'provider': 'antigravity', 'native_session_id': none_native,
            'status': 'completed', 'created_by_board': True,
        }
        fake_items = [{'role': 'assistant', 'text': 'Fallback reply', 'timestamp': '2026-11-20T10:10:00Z', 'images': []}]
        with patch.object(cli_continuations, 'splice_segments', return_value=fake_items):
            self.assertEqual(core_transcripts.read_transcript(board, none_sid)['messages'][0]['reply_source'], 'cli')
            board.sessions[none_sid]['created_by_board'] = False
            self.assertEqual(core_transcripts.read_transcript(board, none_sid)['messages'][0]['reply_source'], 'app')

    def test_claude_entrypoints_incremental_tailing_fork_and_fallbacks(self):
        board = self.make_board()
        root_native = '55555555-5555-4555-8555-555555555555'
        fork_native = '66666666-6666-4666-8666-666666666666'
        root_sid = session_hosts.register('claude', root_native, '/work/demo')
        root_path = self.claude_projects / '-work-demo' / f'{root_native}.jsonl'
        fork_path = self.claude_projects / '-work-demo' / f'{fork_native}.jsonl'

        # Initial Desktop App turn: user carries entrypoint='claude-desktop', assistant omits entrypoint
        write_jsonl(root_path, [
            {'type': 'user', 'entrypoint': 'claude-desktop', 'origin': {'kind': 'human'},
             'timestamp': '2026-11-20T10:00:00Z', 'message': {'role': 'user', 'content': 'App 问题'}},
        ])
        board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'claude', 'native_session_id': root_native, 'status': 'running',
        }
        # First incremental read parses user line and caches last_entrypoint='claude-desktop'
        first = core_transcripts.read_transcript(board, root_sid)['messages']
        self.assertEqual(len(first), 1)
        self.assertNotIn('reply_source', first[0])

        # Second incremental read appends assistant lines WITHOUT entrypoint -> inherits 'claude-desktop' -> 'app'
        write_jsonl(root_path, [
            {'type': 'assistant', 'timestamp': '2026-11-20T10:00:02Z',
             'message': {'role': 'assistant', 'id': 'm1', 'content': [{'type': 'text', 'text': 'App 过程'}]}},
            {'type': 'assistant', 'timestamp': '2026-11-20T10:00:05Z',
             'message': {'role': 'assistant', 'id': 'm2', 'content': [{'type': 'text', 'text': 'App 最终回复'}]}},
        ], append=True)
        board.sessions[root_sid]['status'] = 'completed'
        second = core_transcripts.read_transcript(board, root_sid)['messages']
        self.assertEqual(
            [(m['role'], m['phase'], m.get('reply_source')) for m in second],
            [('user', None, None), ('assistant', 'commentary', 'app'), ('assistant', 'final_answer', 'app')],
        )

        # Third incremental read: Terminal CLI resumes the same file with entrypoint='cli' (assistant omits entrypoint)
        write_jsonl(root_path, [
            {'type': 'user', 'entrypoint': 'cli',
             'timestamp': '2026-11-20T10:02:00Z', 'message': {'role': 'user', 'content': '终端继续问'}},
        ], append=True)
        core_transcripts.read_transcript(board, root_sid)
        write_jsonl(root_path, [
            {'type': 'assistant', 'timestamp': '2026-11-20T10:02:04Z',
             'message': {'role': 'assistant', 'id': 'm3', 'content': [{'type': 'text', 'text': '终端 CLI 回复'}]}},
        ], append=True)
        third = core_transcripts.read_transcript(board, root_sid)['messages']
        self.assertEqual(third[-1]['reply_source'], 'cli')
        self.assertEqual(third[2]['reply_source'], 'app')

        # Fourth: Forked CLI continuation spliced at anchor=3 (even if child assistant lacks entrypoint)
        write_jsonl(fork_path, [
            {'type': 'user', 'entrypoint': 'claude-desktop', 'origin': {'kind': 'human'},
             'timestamp': '2026-11-20T10:00:00Z', 'message': {'role': 'user', 'content': 'App 问题'}},
            {'type': 'assistant', 'timestamp': '2026-11-20T10:00:02Z',
             'message': {'role': 'assistant', 'id': 'm1', 'content': [{'type': 'text', 'text': 'App 过程'}]}},
            {'type': 'assistant', 'timestamp': '2026-11-20T10:00:05Z',
             'message': {'role': 'assistant', 'id': 'm2', 'content': [{'type': 'text', 'text': 'App 最终回复'}]}},
            {'type': 'user', 'entrypoint': 'sdk-cli', 'timestamp': '2026-11-20T10:01:00Z',
             'message': {'role': 'user', 'content': '看板追问'}},
            {'type': 'assistant', 'timestamp': '2026-11-20T10:01:05Z',
             'message': {'role': 'assistant', 'id': 'm_fork', 'content': [{'type': 'text', 'text': '看板 Fork CLI 回复'}]}},
        ])
        cli_continuations.bind_child(
            root_sid, 'claude', fork_native, fork_msg_count=3, app_anchor_count=3, mode='fork', cwd='/work/demo'
        )
        fourth = core_transcripts.read_transcript(board, root_sid)['messages']
        self.assertEqual(
            [(m['role'], m['text'], m.get('reply_source')) for m in fourth],
            [
                ('user', 'App 问题', None),
                ('assistant', 'App 过程', 'app'),
                ('assistant', 'App 最终回复', 'app'),
                ('user', '看板追问', None),
                ('assistant', '看板 Fork CLI 回复', 'cli'),
                ('user', '终端继续问', None),
                ('assistant', '终端 CLI 回复', 'cli'),
            ],
        )

        # Fifth: Missing entrypoint fallback (created_by_board without desktop_local_id -> 'cli'; with desktop_local_id -> 'app')
        no_ep_native = '77777777-7777-4777-8777-777777777777'
        no_ep_sid = session_hosts.register('claude', no_ep_native, '/work/demo')
        no_ep_path = self.claude_projects / '-work-demo' / f'{no_ep_native}.jsonl'
        write_jsonl(no_ep_path, [
            {'type': 'user', 'timestamp': '2026-11-20T11:00:00Z', 'message': {'role': 'user', 'content': '新建任务'}},
            {'type': 'assistant', 'timestamp': '2026-11-20T11:00:05Z',
             'message': {'role': 'assistant', 'id': 'm_new', 'content': [{'type': 'text', 'text': '新建回复'}]}},
        ])
        board.sessions[no_ep_sid] = {
            'session_id': no_ep_sid, 'provider': 'claude', 'native_session_id': no_ep_native,
            'status': 'completed', 'created_by_board': True,
        }
        self.assertEqual(core_transcripts.read_transcript(board, no_ep_sid)['messages'][1]['reply_source'], 'cli')
        board.sessions[no_ep_sid]['desktop_local_id'] = 'local_abc-1'
        self.assertEqual(core_transcripts.read_transcript(board, no_ep_sid)['messages'][1]['reply_source'], 'app')

        # Sixth: Standalone wrap_up box preserves reply_source
        box_native = '88888888-8888-4888-8888-888888888888'
        box_sid = session_hosts.register('claude', box_native, '/work/demo')
        box_path = self.claude_projects / '-work-demo' / f'{box_native}.jsonl'
        write_jsonl(box_path, [
            {'type': 'user', 'entrypoint': 'claude-desktop', 'origin': {'kind': 'human'},
             'timestamp': '2026-11-20T11:05:00Z', 'message': {'role': 'user', 'content': '帮我看下'}},
            {'type': 'assistant', 'timestamp': '2026-11-20T11:05:05Z',
             'message': {'role': 'assistant', 'id': 'm_wrap', 'content': [{
                 'type': 'tool_use', 'id': 'tu_1', 'name': claude_sessions.WRAP_UP_TOOL,
                 'input': {'ask': '继续吗？', 'actions': [{'label': '继续'}]},
             }]}},
        ])
        board.sessions[box_sid] = {
            'session_id': box_sid, 'provider': 'claude', 'native_session_id': box_native, 'status': 'completed',
        }
        box_msgs = core_transcripts.read_transcript(board, box_sid)['messages']
        self.assertEqual(box_msgs[-1]['reply_source'], 'app')
        self.assertTrue(box_msgs[-1]['next_step']['active'])

    def test_codex_desktop_inplace_bridge_legacy_delegation_fork_and_cli_session(self):
        board = self.make_board()

        # 1. Codex Desktop session with App turn, in-place AppServerBridge turn (incremental + env context),
        #    return-to-App turn, legacy delegated_prompt turn, and forked CLI continuation
        app_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a1'
        fork_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a2'
        app_path = self.codex_sessions / '2026' / '11' / '20' / f'rollout-2026-11-20-{app_sid}.jsonl'
        fork_path = self.codex_sessions / '2026' / '11' / '20' / f'rollout-2026-11-20-{fork_sid}.jsonl'

        write_jsonl(app_path, [
            {'type': 'session_meta', 'timestamp': '2026-11-20T10:00:00Z',
             'payload': {'id': app_sid, 'originator': 'Codex Desktop', 'source': 'vscode', 'cwd': '/work/demo'}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:00:01Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': '<environment_context>cwd=/work/demo</environment_context>'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:00:02Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': '桌面端问题 1'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:00:04Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'commentary',
                         'content': [{'type': 'output_text', 'text': '桌面端思考中'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:00:06Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '桌面端回答 1'}]}},
            # In-place AppServerBridge thread/resume turn (with REPLY_LANGUAGE_NOTE)
            {'type': 'response_item', 'timestamp': '2026-11-20T10:01:00Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': '看板追问 1' + prompts.REPLY_LANGUAGE_NOTE}]}},
            # Hidden plumbing record after CLI user prompt must NOT overwrite turn_source back to 'app'
            {'type': 'response_item', 'timestamp': '2026-11-20T10:01:01Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': '<environment_context>updated</environment_context>'}]}},
        ])
        board.sessions[app_sid] = {'session_id': app_sid, 'provider': 'codex', 'status': 'running'}
        board.rollout_paths[app_sid] = app_path
        # Incremental read 1: stops right after CLI user prompt
        chunk1 = core_transcripts.read_transcript(board, app_sid)['messages']
        self.assertEqual(
            [(m['role'], m['phase'], m.get('reply_source')) for m in chunk1],
            [('user', None, None), ('assistant', 'commentary', 'app'), ('assistant', 'final_answer', 'app'), ('user', None, None)],
        )

        # Incremental read 2: assistant replies for the in-place CLI turn -> must inherit turn_source='cli'
        write_jsonl(app_path, [
            {'type': 'response_item', 'timestamp': '2026-11-20T10:01:03Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'commentary',
                         'content': [{'type': 'output_text', 'text': 'CLI 过程记录'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:01:06Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': 'CLI 原地续写回答'}]}},
            # User returns to Codex Desktop App (plain input_text without CLI markers)
            {'type': 'response_item', 'timestamp': '2026-11-20T10:03:00Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': '<session-board-app-sync>summary</session-board-app-sync>'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:03:01Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': '回到桌面端继续'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:03:05Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '回到桌面端回答'}]}},
            # Preview confirmation turn via CLI (<待确认的用户需求>)
            {'type': 'response_item', 'timestamp': '2026-11-20T10:04:00Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': '请先理解并复述下面的用户需求\n<待确认的用户需求>\n改按钮\n</待确认的用户需求>'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:04:05Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '确认复述：改按钮'}]}},
            # In-place turn carrying <session-board-context-handoff>
            {'type': 'response_item', 'timestamp': '2026-11-20T10:04:20Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': cli_continuations.wrap_with_handoff('delta context', '交接追问')}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:04:25Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '交接追问回复'}]}},
            # In-place turn carrying BOARD_IMAGES_MARKER
            {'type': 'response_item', 'timestamp': '2026-11-20T10:04:40Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': '看图提问' + prompts.BOARD_IMAGES_MARKER + '以下是本轮用户上传的图片：\n{"images":[]}\n</codex-board-images>'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:04:45Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '看图回复'}]}},
            # Legacy AppNativeBridge delegated_prompt resets turn_source to 'app'
            {'type': 'response_item', 'timestamp': '2026-11-20T10:05:00Z',
             'payload': {'type': 'function_call_output', 'namespace': 'codex_app', 'name': 'send_message_to_thread',
                         'output': '<codex_delegation><input>历史原生追问</input></codex_delegation>'}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:05:05Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '桌面端原生回复'}]}},
        ], append=True)

        # Forked child rollout (even if its session_meta copied parent's 'Codex Desktop')
        write_jsonl(fork_path, [
            {'type': 'session_meta', 'timestamp': '2026-11-20T10:00:00Z',
             'payload': {'id': fork_sid, 'originator': 'Codex Desktop', 'source': 'vscode', 'cwd': '/work/demo'}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:06:00Z',
             'payload': {'type': 'message', 'role': 'user',
                         'content': [{'type': 'input_text', 'text': 'Fork 续写提问'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T10:06:05Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': 'Fork 续写回复'}]}},
        ])
        board.rollout_paths[fork_sid] = fork_path
        cli_continuations.bind_child(app_sid, 'codex', fork_sid, fork_msg_count=0, app_anchor_count=16, mode='fork')

        full = core_transcripts.read_transcript(board, app_sid)['messages']
        self.assertEqual(
            [(m['role'], m['text'], m.get('reply_source')) for m in full],
            [
                ('user', '桌面端问题 1', None),
                ('assistant', '桌面端思考中', 'app'),
                ('assistant', '桌面端回答 1', 'app'),
                ('user', '看板追问 1', None),
                ('assistant', 'CLI 过程记录', 'cli'),
                ('assistant', 'CLI 原地续写回答', 'cli'),
                ('user', '回到桌面端继续', None),
                ('assistant', '回到桌面端回答', 'app'),
                ('user', '改按钮', None),
                ('assistant', '确认复述：改按钮', 'cli'),
                ('user', '交接追问', None),
                ('assistant', '交接追问回复', 'cli'),
                ('user', '看图提问', None),
                ('assistant', '看图回复', 'cli'),
                ('user', '历史原生追问', None),
                ('assistant', '桌面端原生回复', 'app'),
                ('user', 'Fork 续写提问', None),
                ('assistant', 'Fork 续写回复', 'cli'),
            ],
        )

        # 2. Pure CLI Codex session (originator='codex_cli_rs') -> always 'cli'
        cli_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a3'
        cli_path = self.codex_sessions / '2026' / '11' / '20' / f'rollout-2026-11-20-{cli_sid}.jsonl'
        write_jsonl(cli_path, [
            {'type': 'session_meta', 'timestamp': '2026-11-20T11:00:00Z',
             'payload': {'id': cli_sid, 'originator': 'codex_cli_rs', 'source': 'cli', 'cwd': '/work/demo'}},
            {'type': 'response_item', 'timestamp': '2026-11-20T11:00:01Z',
             'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '终端 Codex'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T11:00:05Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '终端 Codex 回复'}]}},
        ])
        board.sessions[cli_sid] = {'session_id': cli_sid, 'provider': 'codex', 'status': 'completed'}
        board.rollout_paths[cli_sid] = cli_path
        cli_msgs = core_transcripts.read_transcript(board, cli_sid)['messages']
        self.assertEqual(cli_msgs[1]['reply_source'], 'cli')

        # 2b. Codex app-server created session (originator='codex-session-board' even when source='vscode') -> 'cli'
        app_server_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a5'
        app_server_path = self.codex_sessions / '2026' / '11' / '20' / f'rollout-2026-11-20-{app_server_sid}.jsonl'
        write_jsonl(app_server_path, [
            {'type': 'session_meta', 'timestamp': '2026-11-20T11:05:00Z',
             'payload': {'id': app_server_sid, 'originator': 'codex-session-board', 'source': 'vscode', 'cwd': '/work/demo'}},
            {'type': 'response_item', 'timestamp': '2026-11-20T11:05:01Z',
             'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'app-server 问题'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T11:05:05Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': 'app-server 回复'}]}},
        ])
        board.sessions[app_server_sid] = {'session_id': app_server_sid, 'provider': 'codex', 'status': 'completed'}
        board.rollout_paths[app_server_sid] = app_server_path
        self.assertEqual(core_transcripts.read_transcript(board, app_server_sid)['messages'][1]['reply_source'], 'cli')

        # 2c. Missing originator falls back to source='vscode' -> 'app'
        vscode_only_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a6'
        vscode_only_path = self.codex_sessions / '2026' / '11' / '20' / f'rollout-2026-11-20-{vscode_only_sid}.jsonl'
        write_jsonl(vscode_only_path, [
            {'type': 'session_meta', 'timestamp': '2026-11-20T11:06:00Z',
             'payload': {'id': vscode_only_sid, 'source': 'vscode', 'cwd': '/work/demo'}},
            {'type': 'response_item', 'timestamp': '2026-11-20T11:06:01Z',
             'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'IDE 兜底'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T11:06:05Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': 'IDE 兜底回复'}]}},
        ])
        board.sessions[vscode_only_sid] = {'session_id': vscode_only_sid, 'provider': 'codex', 'status': 'completed'}
        board.rollout_paths[vscode_only_sid] = vscode_only_path
        self.assertEqual(core_transcripts.read_transcript(board, vscode_only_sid)['messages'][1]['reply_source'], 'app')

        # 3. Board-created Codex session without session_meta -> fallback to 'cli'
        board_sid = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a4'
        board_path = self.codex_sessions / '2026' / '11' / '20' / f'rollout-2026-11-20-{board_sid}.jsonl'
        write_jsonl(board_path, [
            {'type': 'response_item', 'timestamp': '2026-11-20T11:10:01Z',
             'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '看板新建'}]}},
            {'type': 'response_item', 'timestamp': '2026-11-20T11:10:05Z',
             'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer',
                         'content': [{'type': 'output_text', 'text': '看板新建回复'}]}},
        ])
        board.sessions[board_sid] = {
            'session_id': board_sid, 'provider': 'codex', 'status': 'completed', 'created_by_board': True,
        }
        board.rollout_paths[board_sid] = board_path
        self.assertEqual(core_transcripts.read_transcript(board, board_sid)['messages'][1]['reply_source'], 'cli')

    def test_trae_assistant_messages_report_app_reply_source(self):
        native_id = '0123456789abcdef01234567'
        submit_event = session_hosts.normalize_trae({
            'hook_event_name': 'UserPromptSubmit',
            'session_id': native_id,
            'prompt': 'TRAE 用户消息',
            'cwd': '/work/trae',
            'agent_type': 'solo_agent',
        })
        session_hosts.finish({
            'hook_event_name': 'Stop',
            'session_id': submit_event['session_id'],
            'turn_id': submit_event['turn_id'],
            'last_assistant_message': 'TRAE 助手回复',
        })
        data = session_hosts.transcript(submit_event['session_id'])
        self.assertEqual(len(data['messages']), 2)
        self.assertEqual(data['messages'][0]['role'], 'user')
        self.assertNotIn('reply_source', data['messages'][0])
        self.assertEqual(data['messages'][1]['role'], 'assistant')
        self.assertEqual(data['messages'][1]['reply_source'], 'app')


if __name__ == '__main__':
    unittest.main()
