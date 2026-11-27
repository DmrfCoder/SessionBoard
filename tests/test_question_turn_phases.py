"""Tests for formal proposal/milestone question turns (Antigravity & Claude)."""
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
import server
import session_hosts


def write_jsonl(path, records, *, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 'a' if append else 'w'
    with path.open(mode, encoding='utf-8') as out:
        for record in records:
            out.write(json.dumps(record, ensure_ascii=False) + '\n')


class AntigravityQuestionTurnTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.gemini = self.root / '.gemini'
        self.native = '332da222-af3e-426b-8d07-468d4316b4e7'
        self.tpath = (
            self.gemini / 'antigravity' / 'brain' / self.native
            / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        )
        for target, attr, val in [
            (server, 'DATA_DIR', self.data),
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            (agy, 'GEMINI_HOME', self.gemini),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        agy._paths.clear()
        self.addCleanup(agy._paths.clear)

    def make_board(self):
        return SimpleNamespace(
            lock=threading.RLock(),
            transcript_lock=threading.RLock(),
            sessions={},
            transcripts={},
            antigravity_transcripts={},
            claude_transcripts={},
        )

    def test_inline_ask_question_is_final_answer_even_when_open_turn(self):
        write_jsonl(self.tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T04:00:00Z',
             'content': '<USER_REQUEST>\n梳理合并方案\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:02:00Z', 'status': 'DONE',
             'content': '完整合并设计方案正文，请确认下方选择：',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                 {'question': '你认可这套合并逻辑吗？', 'options': ['认可', '调整']},
             ]}}]},
        ])
        raw, _ = agy.read_messages(self.tpath)
        self.assertTrue(raw[1].get('asks_question'))
        settled = agy.with_phases(raw, open_turn=True)
        self.assertEqual([m['role'] for m in settled], ['user', 'assistant'])
        self.assertEqual(settled[1]['phase'], 'final_answer')
        self.assertNotIn('asks_question', settled[1])

    def test_tool_only_ask_question_promotes_preceding_prose_when_open_turn(self):
        write_jsonl(self.tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T04:00:00Z',
             'content': '<USER_REQUEST>\n给个方案\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:01:00Z', 'status': 'DONE',
             'content': '这是完整方案 A 与方案 B 的对比说明。'},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:01:02Z', 'status': 'DONE',
             'content': None,
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                 {'question': '选哪个方案？', 'options': ['方案 A', '方案 B']},
             ]}}]},
        ])
        raw, _ = agy.read_messages(self.tpath)
        self.assertTrue(raw[2].get('asks_question'))
        self.assertTrue(raw[2].get('tool_only'))
        settled = agy.with_phases(raw, open_turn=True)
        self.assertEqual([m['phase'] for m in settled], [None, 'final_answer', 'commentary'])

    def test_promised_uncalled_question_card_is_final_answer_when_open_turn(self):
        write_jsonl(self.tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T04:00:00Z',
             'content': '<USER_REQUEST>\n出设计稿\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:01:00Z', 'status': 'DONE',
             'content': '以上是详细方案，请在下方问题卡片确认细节：'},
        ])
        raw, _ = agy.read_messages(self.tpath)
        settled = agy.with_phases(raw, open_turn=True)
        self.assertEqual(settled[1]['phase'], 'final_answer')

    def test_board_question_answers_emit_user_bubbles_and_handle_colons(self):
        q1 = '方案：选哪个？'
        q2 = '请确认以上 4 块具体页面与流转设计（保持 App Store 120 正式提审不动）：'
        board_generic = {
            'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
            'created_at': '2026-11-23T04:08:55Z',
            'content': (
                'Created At: 2026-11-23T04:08:55-08:00\n'
                'Completed At: 2026-11-23T04:10:05-08:00\n'
                'Encountered error in step execution: tool call denied by pre-tool hook: '
                '用户在会话看板已回答你的提问（无需再次调用 ask_question 询问同一问题，请直接按以下答复继续执行）：\n'
                f'- {q1}：方案A\n'
                f'- {q2}：(Recommended) 同意这套完整设计，直接开始开发'
            ),
        }
        # Stateless parse_line fallback must handle colons inside question and trailing `：：`
        stateless = agy.parse_line(board_generic)
        self.assertIsNotNone(stateless)
        self.assertEqual(stateless['role'], 'user')
        self.assertTrue(stateless['board'])
        self.assertEqual(
            stateless['text'],
            '方案：选哪个？\n回答：方案A\n\n'
            '请确认以上 4 块具体页面与流转设计（保持 App Store 120 正式提审不动）\n'
            '回答：(Recommended) 同意这套完整设计，直接开始开发',
        )

        # Stateful read_messages matches exact pending_questions prefix even for internal colons without `？`
        q_colon_no_qmark = '发布范围：服务端与客户端（保持 120 不动）'
        write_jsonl(self.tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T04:00:00Z',
             'content': '<USER_REQUEST>\n开始优化\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:02:00Z', 'status': 'DONE',
             'content': '阶段一方案详情。',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                 {'question': q_colon_no_qmark, 'options': ['全量', '仅本地']},
             ]}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
             'created_at': '2026-11-23T04:03:00Z',
             'content': (
                 'Created At: 2026-11-23T04:02:00-08:00\n'
                 'Encountered error in step execution: tool call denied by pre-tool hook: '
                 '用户在会话看板已回答你的提问（无需再次调用 ask_question 询问同一问题，请直接按以下答复继续执行）：\n'
                 f'- {q_colon_no_qmark}：全量：先测再发'
             )},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:04:00Z', 'status': 'DONE',
             'content': None,
             'tool_calls': [{'name': 'read_file', 'args': {'Path': '"/a/b.py"'}}]},
        ])
        state = {}
        raw, _ = agy.read_messages(self.tpath, 0, state=state)
        settled = agy.with_phases(raw, open_turn=True)
        self.assertEqual([m['role'] for m in settled], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual([m['phase'] for m in settled], [None, 'final_answer', None, 'commentary'])
        self.assertEqual(settled[2]['text'], f'{q_colon_no_qmark}\n回答：全量：先测再发')
        self.assertTrue(settled[2]['board'])

    def test_desktop_app_native_answer_pairs_incrementally_and_ignores_errors(self):
        write_jsonl(self.tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-21T03:18:00Z',
             'content': '<USER_REQUEST>\n冷启动增长方案\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-21T03:19:42Z', 'status': 'DONE',
             'content': '冷启动渠道方案如下：',
             'tool_calls': [
                 {'name': 'read_file', 'args': {'Path': '"/a/README.md"'}},
                 {'name': 'ask_question', 'args': {'questions': [
                     {'question': '主推哪些内容平台？'},
                     {'question': '账号策略怎么选：'},
                 ]}},
             ]},
        ])
        state = {}
        first, offset = agy.read_messages(self.tpath, 0, state=state)
        self.assertEqual(len(first), 2)
        self.assertEqual(state.get('pending_questions'), ['主推哪些内容平台？', '账号策略怎么选：'])

        # Append parallel read_file output first, then Desktop App native A1/A2 answer
        write_jsonl(self.tpath, [
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-21T03:19:43Z',
             'content': 'Created At: 2026-11-21T03:19:42-08:00\nShowing lines 1-50 of 50'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-21T03:27:23Z',
             'content': (
                 'Created At: 2026-11-21T03:19:42-08:00\n'
                 'Completed At: 2026-11-21T03:27:23-08:00\n'
                 'Created At: 2026-11-21T03:19:42-08:00\n'
                 'Completed At: 2026-11-21T03:27:23-08:00\n'
                 'A1: 小红书, 抖音个人号\n'
                 'A2: 单独注册新号来发'
             )},
            # Later non-question GENERIC errors (e.g. board stop/cancel) must NOT emit user bubbles
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-21T03:28:00Z', 'status': 'DONE',
             'content': '再确认一步：',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [{'question': '现在发吗？'}]}}]},
            {'step_index': 5, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
             'created_at': '2026-11-21T03:29:00Z',
             'content': (
                 'Created At: 2026-11-21T03:28:00-08:00\n'
                 'Encountered error in step execution: tool call denied by pre-tool hook: 已在看板上停止本轮任务'
             )},
        ], append=True)
        second, offset = agy.read_messages(self.tpath, offset, state=state)
        all_raw = first + second
        settled = agy.with_phases(all_raw, open_turn=True)
        self.assertEqual([m['role'] for m in settled], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual([m['phase'] for m in settled], [None, 'final_answer', None, 'final_answer'])
        self.assertEqual(
            settled[2]['text'],
            '主推哪些内容平台？\n回答：小红书, 抖音个人号\n\n账号策略怎么选\n回答：单独注册新号来发',
        )
        self.assertFalse(settled[2]['board'])

    def test_server_read_antigravity_transcript_preserves_multi_round_proposals_and_answers(self):
        board = self.make_board()
        sid = session_hosts.register('antigravity', self.native, '/work/eat')
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'native_session_id': self.native, 'status': 'running',
        }
        board.antigravity_transcripts[sid] = str(self.tpath)
        write_jsonl(self.tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T04:00:00Z',
             'content': '<USER_REQUEST>\n优化点菜逻辑\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:02:00Z', 'status': 'DONE',
             'content': '第一轮完整架构方案。',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                 {'question': '认可合并逻辑吗？', 'options': ['认可']},
             ]}}]},
        ])
        first = server.read_antigravity_transcript(board, sid)
        self.assertEqual([m['phase'] for m in first['messages']], [None, 'final_answer'])
        self.assertNotIn('asks_question', first['messages'][1])

        # Append board answer, tool call, second proposal + ask_question, desktop answer, and active tool call
        write_jsonl(self.tpath, [
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'ERROR',
             'created_at': '2026-11-23T04:03:00Z',
             'content': (
                 'Created At: 2026-11-23T04:02:00-08:00\n'
                 'Encountered error in step execution: tool call denied by pre-tool hook: '
                 '用户在会话看板已回答你的提问（无需再次调用 ask_question 询问同一问题，请直接按以下答复继续执行）：\n'
                 '- 认可合并逻辑吗？：认可'
             )},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:04:00Z', 'status': 'DONE',
             'content': None,
             'tool_calls': [{'name': 'run_command', 'args': {'toolSummary': '"Inspect code"'}}]},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:05:00Z', 'status': 'DONE',
             'content': '第二轮详细落地方案。',
             'tool_calls': [{'name': 'ask_question', 'args': {'questions': [
                 {'question': '确认发布节奏：', 'options': ['直接开发']},
             ]}}]},
            {'step_index': 5, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-23T04:06:00Z',
             'content': 'Created At: 2026-11-23T04:05:00-08:00\nA1: 直接开发'},
            {'step_index': 6, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-23T04:07:00Z', 'status': 'DONE',
             'content': None,
             'tool_calls': [{'name': 'read_file', 'args': {'Path': '"/work/eat/app.js"'}}]},
        ], append=True)
        second = server.read_antigravity_transcript(board, sid)
        msgs = second['messages']
        self.assertEqual([m['role'] for m in msgs], ['user', 'assistant', 'user', 'assistant', 'assistant', 'user', 'assistant'])
        self.assertEqual([m['phase'] for m in msgs], [None, 'final_answer', None, 'commentary', 'final_answer', None, 'commentary'])
        self.assertEqual(msgs[2]['text'], '认可合并逻辑吗？\n回答：认可')
        self.assertEqual(msgs[5]['text'], '确认发布节奏\n回答：直接开发')
        for m in msgs:
            self.assertNotIn('asks_question', m)


class ClaudeQuestionTurnTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.claude_projects = self.root / '.claude' / 'projects'
        self.native = '67106147-ad80-41d3-94eb-ad1d42c35420'
        self.tpath = self.claude_projects / '-work-demo' / f'{self.native}.jsonl'
        for target, attr, val in [
            (server, 'DATA_DIR', self.data),
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            (cs, 'PROJECTS_DIR', self.claude_projects),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        cs._paths.clear()
        self.addCleanup(cs._paths.clear)

    def make_board(self):
        return SimpleNamespace(
            lock=threading.RLock(),
            transcript_lock=threading.RLock(),
            sessions={},
            transcripts={},
            antigravity_transcripts={},
            claude_transcripts={},
        )

    def test_claude_ask_user_question_and_tool_use_result_answers(self):
        board = self.make_board()
        sid = session_hosts.register('claude', self.native, '/work/demo')
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'claude', 'native_session_id': self.native, 'status': 'running',
        }
        # Poll 1: user asks, assistant writes prose first (as Claude streams text then tool_use)
        write_jsonl(self.tpath, [
            {'type': 'user', 'entrypoint': 'cli', 'origin': {'kind': 'human'},
             'timestamp': '2026-11-23T05:00:00Z', 'message': {'role': 'user', 'content': '规划结算规则'}},
            {'type': 'assistant', 'entrypoint': 'cli', 'timestamp': '2026-11-23T05:00:05Z',
             'message': {'role': 'assistant', 'id': 'm1', 'content': [
                 {'type': 'text', 'text': '以下是两项关键结算规则的权衡分析。'},
             ]}},
        ])
        poll1 = server.read_claude_transcript(board, sid)
        self.assertEqual([m['phase'] for m in poll1['messages']], [None, 'commentary'])

        # Poll 2: standalone AskUserQuestion tool_use arrives while still running
        write_jsonl(self.tpath, [
            {'type': 'assistant', 'entrypoint': 'cli', 'timestamp': '2026-11-23T05:00:06Z',
             'message': {'role': 'assistant', 'id': 'm1', 'content': [
                 {'type': 'tool_use', 'id': 'tu_ask', 'name': 'AskUserQuestion', 'input': {
                     'questions': [{'question': '观察窗口选多长？'}, {'question': '发布方式：'}],
                 }},
             ]}},
        ], append=True)
        poll2 = server.read_claude_transcript(board, sid)
        self.assertEqual([m['phase'] for m in poll2['messages']], [None, 'final_answer'])
        self.assertGreater(poll2['revision'], poll1['revision'], 'promotion to final_answer must bump revision')
        self.assertNotIn('asks_question', poll2['messages'][1])

        # Poll 3: user answers via AskUserQuestion toolUseResult, then assistant continues working
        write_jsonl(self.tpath, [
            {'type': 'user', 'entrypoint': 'cli', 'timestamp': '2026-11-23T05:01:00Z',
             'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'tu_ask', 'content': 'ok'}]},
             'toolUseResult': {
                 'questions': [{'question': '观察窗口选多长？'}, {'question': '发布方式：'}],
                 'answers': {'发布方式：': '先本地验证', '观察窗口选多长？': '3个月 (Recommended)'},
             }},
            {'type': 'assistant', 'entrypoint': 'cli', 'timestamp': '2026-11-23T05:01:05Z',
             'message': {'role': 'assistant', 'id': 'm2', 'content': [
                 {'type': 'text', 'text': '收到确认，开始读取相关代码。'},
                 {'type': 'tool_use', 'id': 'tu_read', 'name': 'Read', 'input': {'file_path': '/work/demo/a.py'}},
             ]}},
        ], append=True)
        poll3 = server.read_claude_transcript(board, sid)
        msgs = poll3['messages']
        self.assertEqual([m['role'] for m in msgs], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual([m['phase'] for m in msgs], [None, 'final_answer', None, 'commentary'])
        self.assertEqual(
            msgs[2]['text'],
            '观察窗口选多长？\n回答：3个月 (Recommended)\n\n发布方式\n回答：先本地验证',
        )

    def test_claude_inline_ask_question_and_error_tool_use_results_ignored(self):
        inline_ask = {
            'type': 'assistant', 'timestamp': '2026-11-23T05:10:00Z',
            'message': {'role': 'assistant', 'id': 'm10', 'content': [
                {'type': 'text', 'text': '请确认是否发布：'},
                {'type': 'tool_use', 'id': 'tu1', 'name': 'AskUserQuestion', 'input': {'questions': []}},
            ]},
        }
        parsed = cs.parse_line(inline_ask)
        self.assertTrue(parsed.get('asks_question'))
        settled = cs.with_phases([parsed], open_turn=True)
        self.assertEqual(settled[0]['phase'], 'final_answer')
        self.assertNotIn('asks_question', settled[0])

        # Hook error / rejection string toolUseResult must NOT emit a user bubble
        for bad_tur in (
            'Error: PreToolUse:AskUserQuestion hook error: 用户在看板上 60 分钟内没有处理这个问题',
            'User rejected tool use',
            {'questions': [{'question': 'x'}], 'answers': {}},
            {'stdout': 'ok'},
        ):
            rec = {
                'type': 'user', 'timestamp': '2026-11-23T05:11:00Z',
                'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'err'}]},
                'toolUseResult': bad_tur,
            }
            self.assertIsNone(cs.parse_line(rec), f'must ignore bad toolUseResult: {bad_tur!r}')

    def test_claude_does_not_promote_earlier_prose_across_tool_result(self):
        write_jsonl(self.tpath, [
            {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-11-23T05:20:00Z',
             'message': {'role': 'user', 'content': '查一下问题'}},
            {'type': 'assistant', 'timestamp': '2026-11-23T05:20:01Z',
             'message': {'role': 'assistant', 'id': 'm1', 'content': [
                 {'type': 'text', 'text': '我先跑一下检查命令'},
                 {'type': 'tool_use', 'id': 'tu1', 'name': 'Bash', 'input': {'command': 'ls'}},
             ]}},
            {'type': 'user', 'timestamp': '2026-11-23T05:20:02Z',
             'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'tu1', 'content': 'ok'}]}},
            {'type': 'assistant', 'timestamp': '2026-11-23T05:20:03Z',
             'message': {'role': 'assistant', 'id': 'm2', 'content': [
                 {'type': 'tool_use', 'id': 'tu2', 'name': 'AskUserQuestion', 'input': {'questions': [{'question': '怎么改？'}]}},
             ]}},
        ])
        raw, _ = cs.read_messages(self.tpath)
        settled = cs.with_phases(raw, open_turn=True)
        self.assertEqual(settled[1]['phase'], 'commentary')


if __name__ == '__main__':
    unittest.main()
