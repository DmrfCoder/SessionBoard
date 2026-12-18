import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from tatai.hosts.codex.transcript import _read_codex_transcript


class _DummyBoard:
    def __init__(self, session_id, rollout_path, status='idle'):
        self.lock = threading.RLock()
        self.sessions = {session_id: {'session_id': session_id, 'status': status, 'cwd': str(rollout_path.parent)}}
        self.rollout_paths = {session_id: rollout_path}
        self.transcripts = {}


def _write_jsonl(path, records):
    with open(path, 'w', encoding='utf-8') as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')


class CodexTranscriptPhaseTests(unittest.TestCase):
    def test_leading_request_survives_user_and_delegation_formatting(self):
        request_id = 'schedule_run_xxx'
        prompt = f'<session-board-request>{request_id}</session-board-request>\n继续检查任务'
        payloads = [
            {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': prompt}]},
            {'type': 'function_call_output', 'namespace': 'codex_app', 'name': 'send_message_to_thread',
             'output': f'<codex_delegation><input>{prompt}</input></codex_delegation>'},
            {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text',
             'text': f'# Context\n## My request:\n{prompt}'}]},
        ]
        for index, payload in enumerate(payloads):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as folder:
                rollout = Path(folder) / 'rollout.jsonl'
                _write_jsonl(rollout, [{'type': 'response_item', 'payload': payload}])
                board = _DummyBoard(f'request-test-{index}', rollout)
                message = _read_codex_transcript(board, f'request-test-{index}')['messages'][0]
                self.assertEqual(message['request_id'], request_id)
                self.assertEqual(message['text'], '继续检查任务')

    def test_missing_phase_promoted_to_final_answer_on_task_complete(self):
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / 'rollout-01.jsonl'
            _write_jsonl(rollout, [
                {'timestamp': '2026-12-01T12:21:00Z', 'type': 'event_msg', 'payload': {'type': 'task_started'}},
                {'timestamp': '2026-12-01T12:21:01Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'user',
                    'content': [{'type': 'input_text', 'text': '给我总结一下架构'}],
                }},
                {'timestamp': '2026-12-01T12:21:02Z', 'type': 'response_item', 'payload': {
                    'type': 'custom_tool_call', 'name': 'exec', 'input': 'ls -la',
                }},
                {'timestamp': '2026-12-01T12:28:00Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': '一、整体定位与架构总结'}],
                }},
                {'timestamp': '2026-12-01T12:28:01Z', 'type': 'event_msg', 'payload': {
                    'type': 'task_complete', 'last_agent_message': '一、整体定位与架构总结',
                }},
            ])
            board = _DummyBoard('sess-gemini-1', rollout, status='running')
            tr = _read_codex_transcript(board, 'sess-gemini-1')
            self.assertEqual(
                [(m['role'], m.get('phase'), bool(m.get('tool_steps'))) for m in tr['messages']],
                [
                    ('user', None, False),
                    ('assistant', 'commentary', True),
                    ('assistant', 'final_answer', False),
                ],
            )

    def test_missing_phase_intermediate_text_stays_commentary_and_running_turn_waits(self):
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / 'rollout-02.jsonl'
            records = [
                {'timestamp': '2026-12-01T12:21:00Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'user',
                    'content': [{'type': 'input_text', 'text': '第一问'}],
                }},
                {'timestamp': '2026-12-01T12:21:01Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': '我先看下代码'}],
                }},
                {'timestamp': '2026-12-01T12:21:02Z', 'type': 'response_item', 'payload': {
                    'type': 'custom_tool_call', 'name': 'exec', 'input': 'git status',
                }},
                {'timestamp': '2026-12-01T12:21:10Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': '第一问结论'}],
                }},
                {'timestamp': '2026-12-01T12:22:00Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'user',
                    'content': [{'type': 'input_text', 'text': '第二问'}],
                }},
                {'timestamp': '2026-12-01T12:22:05Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'assistant',
                    'content': [{'type': 'output_text', 'text': '第二问回复'}],
                }},
            ]
            _write_jsonl(rollout, records)
            board = _DummyBoard('sess-gemini-2', rollout, status='running')
            tr_running = _read_codex_transcript(board, 'sess-gemini-2')
            self.assertEqual(
                [(m['role'], m.get('phase')) for m in tr_running['messages']],
                [
                    ('user', None),
                    ('assistant', 'commentary'),
                    ('assistant', 'final_answer'),
                    ('user', None),
                    ('assistant', 'commentary'),
                ],
            )
            board.sessions['sess-gemini-2']['status'] = 'idle'
            tr_done = _read_codex_transcript(board, 'sess-gemini-2')
            self.assertEqual(
                [(m['role'], m.get('phase')) for m in tr_done['messages']],
                [
                    ('user', None),
                    ('assistant', 'commentary'),
                    ('assistant', 'final_answer'),
                    ('user', None),
                    ('assistant', 'final_answer'),
                ],
            )
            self.assertGreater(tr_done['revision'], tr_running['revision'])

    def test_explicit_commentary_and_tool_only_are_never_promoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            rollout = Path(tmp) / 'rollout-03.jsonl'
            _write_jsonl(rollout, [
                {'timestamp': '2026-12-01T12:21:00Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'user',
                    'content': [{'type': 'input_text', 'text': '检查一下'}],
                }},
                {'timestamp': '2026-12-01T12:21:01Z', 'type': 'response_item', 'payload': {
                    'type': 'message', 'role': 'assistant', 'phase': 'commentary',
                    'content': [{'type': 'output_text', 'text': '正在检查中'}],
                }},
                {'timestamp': '2026-12-01T12:21:02Z', 'type': 'event_msg', 'payload': {'type': 'turn_aborted'}},
            ])
            board = _DummyBoard('sess-gpt-abort', rollout, status='idle')
            tr = _read_codex_transcript(board, 'sess-gpt-abort')
            self.assertEqual(
                [(m['role'], m.get('phase')) for m in tr['messages']],
                [('user', None), ('assistant', 'commentary')],
            )


if __name__ == '__main__':
    unittest.main()
