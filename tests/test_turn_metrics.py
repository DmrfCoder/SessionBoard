"""Tests for per-turn duration & token metrics across Antigravity, Codex, Claude, TRAE, and Teams."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

import antigravity_sessions
import claude_sessions
import session_hosts
from tatai import paths
from tatai.core.turn_metrics import attach_turn_metrics, merge_usage_list, normalize_usage, subtract_usage
from tatai.core import teams
from tatai.hosts.antigravity.transcript import read_antigravity_transcript
from tatai.hosts.claude.transcript import read_claude_transcript
from tatai.hosts.codex.transcript import _read_codex_transcript


def _make_board(session_id, provider, **extra):
    task = {
        'session_id': session_id,
        'provider': provider,
        'native_session_id': extra.pop('native_session_id', session_id),
        'status': extra.pop('status', 'completed'),
        'cwd': '/tmp/proj',
        **extra,
    }
    return SimpleNamespace(
        lock=threading.RLock(),
        sessions={session_id: task},
        transcripts={},
        rollout_paths={},
        antigravity_transcripts={},
        claude_transcripts={},
    )


class TurnMetricsUnitTests(unittest.TestCase):
    def test_channel_prompt_cache_ttl(self):
        cases = [('codex', 'aiden_gw/gemini-4-neon', 540.0),
                 ('antigravity', 'proxy/gemini-4', 540.0),
                 (' ANTIGRAVITY ', ' GEMINI-4 ', 1080.0),
                 ('claude', '', 300.0), ('codex', 'aiden_gw/claude-opus', 300.0),
                 ('codex', 'aiden_gw/aiu-gpt-6.1-sol', 600.0),
                 ('antigravity', 'aiden_gw/gpt-6.1-sol', 600.0),
                 ('unknown', '', 600.0), (None, None, 600.0)]
        for host, model, expected in cases:
            with self.subTest(host=host, model=model):
                self.assertEqual(teams.channel_prompt_cache_ttl_secs(host, model), expected)

    def test_explicit_verdict_head_tail_and_wrappers(self):
        for token, expected in [('CLEAN', 'PASS'), ('CHANGES_REQUESTED', 'REVISE'),
                                ('BLOCKED', 'REVISE'), ('未通过', 'REVISE')]:
            for prefix in ('增量复审结论', '复审结论', 'Verdict'):
                with self.subTest(token=token, prefix=prefix):
                    text = f'**{prefix}：** `{token}`\n' + '正文。' * 600
                    self.assertEqual(teams.parse_verdict(text, default=None)[0], expected)
        self.assertEqual(teams.parse_verdict('`复审结论`: `BLOCKED`')[0], 'REVISE')
        self.assertEqual(teams.parse_verdict('结论：BLOCKED\n' + '正文。' * 600
                                            + '\n结论：CLEAN\n结论：REVISE')[0], 'REVISE')
        self.assertEqual(teams.parse_verdict('结论：REVISE\n' + '正文。' * 600
                                            + '\n结论：CLEAN')[0], 'PASS')
        for text in ('验收通过\n' + '正文。' * 600,
                     '正文。' * 300 + '结论：REVISE\n' + '正文。' * 600,
                     '```\n结论：BLOCKED\n```\n' + '正文。' * 600):
            self.assertEqual(teams.parse_verdict(text, default=None), (None, ''))
        self.assertEqual(teams.parse_verdict('正文。' * 600 + '验收不通过')[0], 'REVISE')

    def test_prefix_cache_channel_capabilities(self):
        cases = [
            ('codex', '', True), (' CODEX ', ' GPT-6.1-SOL ', True),
            ('codex', 'aiden_gw/gpt-6.1-sol', False),
            ('codex', 'gpt-6.1-terra', True),
            ('codex', 'openai/gpt-6.1-terra', True),
            ('codex', 'codex/gpt-6.1-terra', True),
            ('codex', 'coco_gw/gpt-6.1-sol', False),
            ('codex', 'ark/gpt-6.1-sol', False),
            ('codex', 'aiden_gw/gemini-4-neon', False),
            ('claude', 'gpt-6.1', False), ('antigravity', 'gpt-6.1', False),
            ('unknown', '', False), ('unknown', 'unknown', False),
            ('unknown', 'aiden_gw/o3', False), ('unknown', 'o4-mini', True),
            ('unknown', 'o1', True), ('unknown', 'codex-model', True),
        ]
        cases.extend(('codex', family, False) for family in ('claude', 'deepseek', 'qwen', 'kimi', 'glm'))
        for host, model, expected in cases:
            with self.subTest(host=host, model=model):
                self.assertIs(teams.effort_change_preserves_prefix_cache(host, model), expected)

    def test_effort_rank_is_the_shared_order_and_unknown_is_zero(self):
        self.assertEqual([teams.effort_rank(value) for value in teams.VALID_DELEGATE_EFFORTS],
                         [1, 2, 3, 4, 5, 6])
        self.assertEqual(teams.effort_rank(' HIGH '), 4)
        for value in (None, '', 'unknown', 4, [], {}):
            with self.subTest(value=value):
                self.assertEqual(teams.effort_rank(value), 0)

    def test_merge_usage_latches_first_input_call_and_keeps_totals(self):
        output_only = normalize_usage(output_tokens=10)
        cold = normalize_usage(input_tokens=400000, output_tokens=20)
        hot = normalize_usage(cache_read_tokens=400000, output_tokens=30)
        merged = merge_usage_list([None, output_only, cold, hot])
        self.assertEqual(merged['total_tokens'], 800060)
        self.assertEqual(merged['input_tokens'], 400000)
        self.assertEqual(merged['cache_read_tokens'], 400000)
        self.assertEqual(merged['steps'], 3)
        self.assertEqual(merged['first_call_input_tokens'], 400000)
        self.assertEqual(merged['first_call_cache_read_tokens'], 0)
        self.assertNotIn('first_call_cache_write_tokens', merged)
        written = merge_usage_list([normalize_usage(cache_write_tokens=50)])
        self.assertEqual(written['first_call_cache_write_tokens'], 50)
        cached = merge_usage_list([normalize_usage(cache_read_tokens=50)])
        self.assertEqual(cached['first_call_input_tokens'], 0)
        self.assertEqual(cached['first_call_cache_read_tokens'], 50)
        fallback = merge_usage_list([output_only])
        self.assertEqual(fallback['first_call_input_tokens'], 0)
        self.assertEqual(fallback['first_call_cache_read_tokens'], 0)
        self.assertIsNone(merge_usage_list([None, {}]))

    def test_attach_optional_first_call_fields_and_legacy_shape(self):
        usage = normalize_usage(input_tokens=100, output_tokens=20)
        expected = dict(tokens=120, input_tokens=100, cache_read_tokens=0,
                        cache_write_tokens=0, output_tokens=20)
        cur, _ = attach_turn_metrics([{'role': 'assistant', 'text': 'done'}], fallback_last_usage=usage)
        self.assertEqual(cur, expected)
        first = dict(first_call_input_tokens=100, first_call_cache_read_tokens=0,
                     first_call_cache_write_tokens=10)
        cur, _ = attach_turn_metrics([{'role': 'assistant', 'text': 'done'}], fallback_last_usage={**usage, **first})
        self.assertEqual(cur, {**expected, **first})
        cur, _ = attach_turn_metrics([{'role': 'assistant', 'text': 'done'}], fallback_last_usage={
            **usage, 'first_call_input_tokens': -1, 'first_call_cache_read_tokens': True,
            'first_call_cache_write_tokens': '10',
        })
        self.assertEqual(cur, expected)

    def test_normalize_and_subtract_usage_codex_vs_anthropic_style(self):
        # Codex: input_tokens already includes cached_input_tokens
        delta = subtract_usage(
            {
                'input_tokens': 250000,
                'cached_input_tokens': 240000,
                'cache_write_input_tokens': 0,
                'output_tokens': 1200,
                'reasoning_output_tokens': 400,
                'total_tokens': 251200,
            },
            {
                'input_tokens': 200000,
                'cached_input_tokens': 195000,
                'cache_write_input_tokens': 0,
                'output_tokens': 500,
                'reasoning_output_tokens': 100,
                'total_tokens': 200500,
            },
            codex_style=True,
        )
        self.assertEqual(delta['total_tokens'], 50700)
        self.assertEqual(delta['input_tokens'], 5000)      # (50000 raw in) - (45000 cached)
        self.assertEqual(delta['cache_read_tokens'], 45000)
        self.assertEqual(delta['output_tokens'], 700)
        self.assertEqual(delta['reasoning_tokens'], 300)

        # Anthropic/Antigravity: input_tokens is uncached, total is sum
        norm = normalize_usage(
            input_tokens=1500,
            cache_read_tokens=12000,
            cache_write_tokens=300,
            output_tokens=200,
            codex_style=False,
        )
        self.assertEqual(norm['total_tokens'], 14000)
        self.assertEqual(norm['input_tokens'], 1500)
        self.assertEqual(norm['cache_read_tokens'], 12000)
        self.assertEqual(norm['cache_write_tokens'], 300)
        self.assertEqual(norm['output_tokens'], 200)

    def test_antigravity_transcript_per_turn_metrics_and_live_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / 'transcript.jsonl'
            rows = [
                {
                    'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                    'created_at': '2026-11-28T00:00:00Z', 'content': '第一轮问题',
                },
                {
                    'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
                    'created_at': '2026-11-28T00:00:10Z',
                    'input_tokens': 1000, 'cache_read_tokens': 5000, 'output_tokens': 100,
                    'tool_calls': [{'name': 'read_file', 'args': {'Path': '/tmp/a.py'}}],
                },
                {
                    'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
                    'created_at': '2026-11-28T00:00:25Z',
                    'input_tokens': 500, 'cache_read_tokens': 6000, 'output_tokens': 250,
                    'content': '第一轮回复完成',
                },
                {
                    'step_index': 3, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
                    'created_at': '2026-11-28T00:01:00Z', 'content': '第二轮问题',
                },
                {
                    'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
                    'created_at': '2026-11-28T00:01:12Z',
                    'input_tokens': 2000, 'cache_read_tokens': 8000, 'output_tokens': 400,
                    'content': '第二轮回复完成',
                },
            ]
            tpath.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')

            # turn_stats keeps backwards-compatible exact keys
            self.assertEqual(antigravity_sessions.turn_stats(tpath), {'last_turn_tokens': 10400})
            summary = antigravity_sessions.turn_metrics_summary(tpath)
            self.assertEqual(summary['last_turn_tokens'], 10400)
            self.assertEqual(summary['last_turn_duration_ms'], 12000)
            self.assertEqual(summary['last_turn_usage']['input_tokens'], 2000)
            self.assertEqual(summary['last_turn_usage']['cache_read_tokens'], 8000)
            self.assertEqual(summary['last_turn_usage']['output_tokens'], 400)

            sid = '11111111-1111-4111-8111-111111111111'
            board = _make_board(sid, 'antigravity', status='completed')
            board.antigravity_transcripts[sid] = tpath
            with patch.object(paths, 'DATA_DIR', Path(tmp)):
                tr = read_antigravity_transcript(board, sid)

            finals = [m for m in tr['messages'] if m.get('role') == 'assistant' and m.get('phase') == 'final_answer']
            self.assertEqual(len(finals), 2)
            # Turn 1: 25s, (1000+500)+(5000+6000)+(100+250) = 12850 tok
            self.assertEqual(finals[0]['turn_metrics']['duration_ms'], 25000)
            self.assertEqual(finals[0]['turn_metrics']['tokens'], 12850)
            self.assertEqual(finals[0]['turn_metrics']['steps'], 2)
            # Turn 2: 12s, 10400 tok
            self.assertEqual(finals[1]['turn_metrics']['duration_ms'], 12000)
            self.assertEqual(finals[1]['turn_metrics']['tokens'], 10400)
            self.assertEqual(tr['current_turn_metrics']['tokens'], 10400)
            self.assertNotIn('_usage', finals[0])

            # Running mode exposes active live current_turn_metrics without stamping final duration on open message
            board.sessions[sid]['status'] = 'running'
            with patch.object(paths, 'DATA_DIR', Path(tmp)):
                tr_live = read_antigravity_transcript(board, sid)
            self.assertTrue(tr_live['current_turn_metrics']['active'])
            self.assertEqual(tr_live['current_turn_metrics']['tokens'], 10400)
            self.assertIn('started_at', tr_live['current_turn_metrics'])

    def test_codex_transcript_back_attaches_post_answer_token_count_and_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            rpath = Path(tmp) / 'rollout-22222222-2222-4222-8222-222222222222.jsonl'
            rows = [
                {'timestamp': '2026-11-28T00:00:00.000Z', 'type': 'session_meta', 'payload': {'originator': 'Codex Desktop'}},
                {'timestamp': '2026-11-28T00:00:01.000Z', 'type': 'event_msg', 'payload': {'type': 'task_started'}},
                {
                    'timestamp': '2026-11-28T00:00:01.100Z', 'type': 'response_item',
                    'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '你好'}]},
                },
                {
                    'timestamp': '2026-11-28T00:00:05.000Z', 'type': 'event_msg',
                    'payload': {
                        'type': 'token_count',
                        'info': {
                            'total_token_usage': {
                                'input_tokens': 10000, 'cached_input_tokens': 8000,
                                'cache_write_input_tokens': 0, 'output_tokens': 120,
                                'reasoning_output_tokens': 40, 'total_tokens': 10120,
                            }
                        },
                    },
                },
                {
                    'timestamp': '2026-11-28T00:00:10.000Z', 'type': 'response_item',
                    'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': '处理好了'}]},
                },
                # Final token_count and task_complete arrive AFTER final_answer!
                {
                    'timestamp': '2026-11-28T00:00:10.020Z', 'type': 'event_msg',
                    'payload': {
                        'type': 'token_count',
                        'info': {
                            'total_token_usage': {
                                'input_tokens': 15000, 'cached_input_tokens': 12000,
                                'cache_write_input_tokens': 0, 'output_tokens': 350,
                                'reasoning_output_tokens': 100, 'total_tokens': 15350,
                            }
                        },
                    },
                },
                {'timestamp': '2026-11-28T00:00:10.100Z', 'type': 'event_msg', 'payload': {'type': 'task_complete', 'duration_ms': 9100}},
            ]
            rpath.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
            sid = '22222222-2222-4222-8222-222222222222'
            board = _make_board(sid, 'codex', status='completed')
            board.rollout_paths[sid] = rpath
            with patch.object(paths, 'DATA_DIR', Path(tmp)):
                tr = _read_codex_transcript(board, sid)

            finals = [m for m in tr['messages'] if m.get('role') == 'assistant' and m.get('phase') == 'final_answer']
            self.assertEqual(len(finals), 1)
            tm = finals[0]['turn_metrics']
            self.assertEqual(tm['duration_ms'], 9100)
            self.assertEqual(tm['tokens'], 15350)
            self.assertEqual(tm['input_tokens'], 3000)
            self.assertEqual(tm['cache_read_tokens'], 12000)
            self.assertEqual(tm['output_tokens'], 350)
            self.assertEqual(tm['reasoning_tokens'], 100)

    def test_claude_transcript_dedups_message_ids_including_tool_only_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = Path(tmp) / '33333333-3333-4333-8333-333333333333.jsonl'
            rows = [
                {
                    'type': 'user', 'timestamp': '2026-11-28T00:10:00.000Z',
                    'message': {'role': 'user', 'content': '帮我看下日志'},
                },
                {
                    'type': 'assistant', 'timestamp': '2026-11-28T00:10:04.000Z',
                    'message': {
                        'id': 'msg_tool_1', 'model': 'claude-opus-4-6',
                        'content': [{'type': 'tool_use', 'name': 'Read', 'input': {'file_path': '/tmp/a.log'}}],
                        'usage': {'input_tokens': 1000, 'cache_read_input_tokens': 4000, 'cache_creation_input_tokens': 200, 'output_tokens': 80},
                    },
                },
                {
                    'type': 'assistant', 'timestamp': '2026-11-28T00:10:15.500Z',
                    'message': {
                        'id': 'msg_final_1', 'model': 'claude-opus-4-6',
                        'content': [{'type': 'text', 'text': '已看完日志，没有异常。'}],
                        'usage': {'input_tokens': 1500, 'cache_read_input_tokens': 5000, 'cache_creation_input_tokens': 0, 'output_tokens': 150},
                    },
                },
            ]
            cpath.write_text('\n'.join(json.dumps(r) for r in rows) + '\n', encoding='utf-8')
            # turn_stats preserves exact existing return shape
            self.assertEqual(claude_sessions.turn_stats(cpath), {'model': 'claude-opus-4-6', 'last_turn_tokens': 11930})
            detail = claude_sessions.turn_metrics_summary(cpath)
            self.assertEqual(detail['last_turn_duration_ms'], 15500)
            self.assertEqual(detail['last_turn_usage']['cache_write_tokens'], 200)

            sid = '33333333-3333-4333-8333-333333333333'
            board = _make_board(sid, 'claude', status='completed')
            board.claude_transcripts[sid] = cpath
            with patch.object(paths, 'DATA_DIR', Path(tmp)):
                tr = read_claude_transcript(board, sid)

            finals = [m for m in tr['messages'] if m.get('role') == 'assistant' and m.get('phase') == 'final_answer']
            self.assertEqual(len(finals), 1)
            tm = finals[0]['turn_metrics']
            self.assertEqual(tm['duration_ms'], 15500)
            self.assertEqual(tm['tokens'], 11930)
            self.assertEqual(tm['input_tokens'], 2500)
            self.assertEqual(tm['cache_read_tokens'], 9000)
            self.assertEqual(tm['cache_write_tokens'], 200)
            self.assertEqual(tm['output_tokens'], 230)
            self.assertEqual(tm['steps'], 2)

    def test_empty_running_transcript_uses_fallback_turn_started_at(self):
        now = time.time() - 7.0
        cur, _ = attach_turn_metrics([], open_turn=True, fallback_turn_started_at=now, fallback_last_tokens=1500)
        self.assertIsNotNone(cur)
        self.assertTrue(cur['active'])
        self.assertEqual(cur['tokens'], 1500)
        self.assertGreaterEqual(cur['duration_ms'], 6000)


if __name__ == '__main__':
    unittest.main()
