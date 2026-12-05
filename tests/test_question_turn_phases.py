"""Tests for formal proposal/milestone question turns in Tatai (Antigravity & Claude)."""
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

import antigravity_sessions as agy
import claude_sessions as cs
import cli_continuations
import session_hosts
from tatai import paths
from tatai.core import transcripts as core_transcripts


def write_jsonl(path, records, *, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 'a' if append else 'w'
    with path.open(mode, encoding='utf-8') as out:
        for record in records:
            out.write(json.dumps(record, ensure_ascii=False) + '\n')


class TataiQuestionTurnTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.gemini = self.root / '.gemini'
        self.claude_projects = self.root / '.claude' / 'projects'
        for target, attr, val in [
            (paths, 'DATA_DIR', self.data),
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            (agy, 'GEMINI_HOME', self.gemini),
            (cs, 'PROJECTS_DIR', self.claude_projects),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        agy._paths.clear()
        cs._paths.clear()
        self.addCleanup(agy._paths.clear)
        self.addCleanup(cs._paths.clear)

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

    def test_tatai_antigravity_question_turns_preserve_tool_steps_and_user_answers(self):
        board = self.make_board()
        native = '332da222-af3e-426b-8d07-468d4316b4e7'
        sid = session_hosts.register('antigravity', native, '/work/eat')
        tpath = self.gemini / 'antigravity' / 'brain' / native / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'native_session_id': native, 'status': 'running',
        }
        board.antigravity_transcripts[sid] = str(tpath)

        write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T04:00:00Z',
             'content': '<USER_REQUEST>\n重构点菜流\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:02:00Z', 'status': 'DONE',
             'content': '完整合并设计方案。',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                 {'question': '请确认以上 4 块设计：', 'options': ['同意']},
             ]}}]},
        ])
        first = core_transcripts.read_transcript(board, sid)
        self.assertEqual([m['phase'] for m in first['messages']], [None, 'final_answer'])
        self.assertEqual(first['messages'][1]['tool_steps'][0]['name'], 'ask_question')
        self.assertNotIn('asks_question', first['messages'][1])

        write_jsonl(tpath, [
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
             'created_at': '2026-11-23T04:03:00Z',
             'content': (
                 'Created At: 2026-11-23T04:02:00-08:00\n'
                 'Encountered error in step execution: tool call denied by pre-tool hook: '
                 '用户在会话看板已回答你的提问（无需再次调用 ask_question 询问同一问题，请直接按以下答复继续执行）：\n'
                 '- 请确认以上 4 块设计：：同意'
             )},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:04:00Z', 'status': 'DONE',
             'content': '第二步方案如下：',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                 {'question': '选哪个平台？'},
             ]}}]},
            {'step_index': 4, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-23T04:05:00Z',
             'content': 'Created At: 2026-11-23T04:04:00-08:00\nA1: 小红书'},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:06:00Z', 'status': 'DONE',
             'content': None,
             'tool_calls': [{'name': 'edit_file', 'args': {'Path': '"/work/eat/app.js"'}}]},
        ], append=True)
        second = core_transcripts.read_transcript(board, sid)
        msgs = second['messages']
        self.assertEqual([m['role'] for m in msgs], ['user', 'assistant', 'user', 'assistant', 'user', 'assistant'])
        self.assertEqual([m['phase'] for m in msgs], [None, 'final_answer', None, 'final_answer', None, 'commentary'])
        self.assertEqual(msgs[2]['text'], '请确认以上 4 块设计\n回答：同意')
        self.assertEqual(msgs[4]['text'], '选哪个平台？\n回答：小红书')
        self.assertEqual(msgs[5]['tool_steps'][0]['name'], 'edit_file')

    def test_tatai_claude_question_turns_preserve_tool_steps_and_answers(self):
        board = self.make_board()
        native = '67106147-ad80-41d3-94eb-ad1d42c35420'
        sid = session_hosts.register('claude', native, '/work/demo')
        tpath = self.claude_projects / '-work-demo' / f'{native}.jsonl'
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'claude', 'native_session_id': native, 'status': 'running',
        }

        write_jsonl(tpath, [
            {'type': 'user', 'entrypoint': 'cli', 'origin': {'kind': 'human'},
             'timestamp': '2026-11-23T05:00:00Z', 'message': {'role': 'user', 'content': '设计方案'}},
            {'type': 'assistant', 'entrypoint': 'cli', 'timestamp': '2026-11-23T05:00:05Z',
             'message': {'role': 'assistant', 'id': 'm1', 'content': [
                 {'type': 'text', 'text': '方案如下，请确认：'},
             ]}},
            {'type': 'assistant', 'entrypoint': 'cli', 'timestamp': '2026-11-23T05:00:06Z',
             'message': {'role': 'assistant', 'id': 'm1', 'content': [
                 {'type': 'tool_use', 'id': 'tu_ask', 'name': 'AskUserQuestion', 'input': {
                     'questions': [{'question': '选哪套方案？'}],
                 }},
             ]}},
        ])
        first = core_transcripts.read_transcript(board, sid)
        self.assertEqual([m['phase'] for m in first['messages']], [None, 'final_answer'])
        self.assertEqual(first['messages'][1]['tool_steps'][0]['name'], 'AskUserQuestion')
        self.assertEqual(first['messages'][1]['tool_steps'][0]['kind'], 'question')
        self.assertNotIn('asks_question', first['messages'][1])

        write_jsonl(tpath, [
            {'type': 'user', 'entrypoint': 'cli', 'timestamp': '2026-11-23T05:01:00Z',
             'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'tu_ask', 'content': 'ok'}]},
             'toolUseResult': {
                 'questions': [{'question': '选哪套方案？'}],
                 'answers': {'选哪套方案？': '方案 A'},
             }},
            {'type': 'assistant', 'entrypoint': 'cli', 'timestamp': '2026-11-23T05:01:05Z',
             'message': {'role': 'assistant', 'id': 'm2', 'content': [
                 {'type': 'tool_use', 'id': 'tu_read', 'name': 'Read', 'input': {'file_path': '/work/demo/x.py'}},
             ]}},
        ], append=True)
        second = core_transcripts.read_transcript(board, sid)
        msgs = second['messages']
        self.assertEqual([m['role'] for m in msgs], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual([m['phase'] for m in msgs], [None, 'final_answer', None, 'commentary'])
        self.assertEqual(msgs[2]['text'], '选哪套方案？\n回答：方案 A')
        self.assertEqual(msgs[3]['tool_steps'][0]['name'], 'Read')

    def test_antigravity_command_output_echoing_board_answer_is_not_misparsed_as_user_message(self):
        board = self.make_board()
        native = 'd1b22016-2ea1-4a43-8177-0e25932b7dab'
        sid = session_hosts.register('antigravity', native, '/work/demo')
        tpath = self.gemini / 'antigravity' / 'brain' / native / '.system_generated' / 'logs' / 'transcript.jsonl'
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'native_session_id': native, 'status': 'running',
        }
        write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-12-04T06:55:00Z',
             'content': '<USER_REQUEST>\n排查复核节点豁免问题\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-12-04T06:56:00Z', 'status': 'DONE',
             'content': '先查看另一条会话日志。',
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'python3 dump.py'}}]},
            # Normal DONE run_command output containing dumped transcript text with the board answer marker
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-12-04T06:59:11Z',
             'content': (
                 'Created At: 2026-12-04T14:59:11+08:00\n'
                 'Completed At: 2026-12-04T14:59:15+08:00\n'
                 'Command exited with code 0.\n\n'
                 'Command output:\n'
                 '=== L72 [GENERIC] ===\n'
                 'Encountered error in step execution: tool call denied by pre-tool hook: '
                 '用户在会话看板已回答你的提问（无需再次调用 ask_question 询问同一问题，请直接按以下答复继续执行）：\n'
                 '- Libra 6032630 缺少 toutiao.settings.settings？：补上配置'
             )},
            # Even a failed run_command (status=ERROR) whose stdout contains the marker must not be misparsed
            {'step_index': 3, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
             'created_at': '2026-12-04T06:59:20Z',
             'content': (
                 'Created At: 2026-12-04T14:59:20+08:00\n'
                 'Command exited with code 1.\n'
                 '用户在会话看板已回答你的提问：\n'
                 '- 假问题？：假回答'
             )},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-12-04T06:59:30Z', 'status': 'DONE',
             'content': '已定位原因。'},
        ])

        result = core_transcripts.read_transcript(board, sid)
        msgs = result['messages']
        user_msgs = [m for m in msgs if m['role'] == 'user']
        self.assertEqual(len(user_msgs), 1)
        self.assertEqual(user_msgs[0]['text'], '排查复核节点豁免问题')
        self.assertFalse(any('Libra 6032630' in (m.get('text') or '') for m in msgs))

        # Turn metrics boundary must also ignore the echoed command output
        metrics = agy.turn_metrics_summary(tpath)
        self.assertEqual(metrics.get('turn_started_at'), agy._parse_timestamp('2026-12-04T06:55:00Z'))


if __name__ == '__main__':
    unittest.main()
