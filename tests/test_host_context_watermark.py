"""Unit and HTTP tests for Workstream 1C: Codex/Claude context watermark & team inheritance."""
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(ROOT / 'scripts'))

import claude_hook_dispatch  # noqa: E402
import claude_sessions  # noqa: E402
import claude_statusline  # noqa: E402
import cli_continuations  # noqa: E402
import cli_turn_runner  # noqa: E402
import session_hosts  # noqa: E402
from tatai import paths  # noqa: E402
from tatai.core import board as core_board  # noqa: E402
from tatai.core import teams  # noqa: E402
from tatai.hosts.codex import transcript as codex_transcript  # noqa: E402
from tatai.hosts.codex import watch as codex_watch  # noqa: E402
from tatai.web import handler as web_handler  # noqa: E402
from tatai.web import routes as web_routes  # noqa: E402
from tatai.web.handlers import antigravity as antigravity_handlers  # noqa: E402
from tatai.web.handlers import claude as claude_handlers  # noqa: E402
from tatai.web.handlers import followups as followup_handlers  # noqa: E402


CODEX_SID = '11111111-1111-4111-8111-111111111111'
CODEX_CHILD = '22222222-2222-4222-8222-222222222222'
CLAUDE_NATIVE = '33333333-3333-4333-8333-333333333333'
TEAM_SID = '44444444-4444-4444-8444-444444444444'
AGY_WORKER_SID = '55555555-5555-4555-8555-555555555555'
CLAUDE_WORKER_SID = '66666666-6666-4666-8666-666666666666'
CODEX_WORKER_SID = '77777777-7777-4777-8777-777777777777'


class _DummyCodexBoard:
    def __init__(self, observed_since=0.0):
        self.lock = threading.RLock()
        self.observed_since = observed_since
        self.sessions = {}
        self.rollout_paths = {}
        self.excluded_sessions = set()
        self.followups = {}
        self.transcripts = {}
        self.read_markers = {}
        self.events = []

    def record_rollout_event(self, session_id, event, when, turn_id=None, title=None):
        self.events.append((session_id, event, when, turn_id, title))

    def advance_read_marker(self, session_id, seen_at):
        return False


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8') as out:
        for rec in records:
            out.write(json.dumps(rec, ensure_ascii=False) + '\n')


class CodexContextWatermarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tatai-codex-ctx-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data_dir = self.root / 'data'
        self.sessions_dir = self.root / 'codex_sessions' / '2026' / '12' / '03'
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        for p in (
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(paths, 'SESSIONS_DIR', self.root / 'codex_sessions'),
            patch.object(paths, 'GLOBAL_STATE', self.root / '.codex-global-state.json'),
            patch.object(session_hosts, 'DATA_DIR', self.data_dir),
            patch.object(session_hosts, 'DB', self.data_dir / 'hosts.sqlite3'),
            patch.object(codex_watch, 'persist_observed', lambda board: None),
            patch.object(codex_watch, 'sync_codex_app_unread', lambda board, state=None: False),
        ):
            p.start()
            self.addCleanup(p.stop)
        cli_continuations._invalidate_cache()

    def test_watch_extracts_codex_context_without_double_counting_cached_and_tracks_compactions(self):
        rollout = self.sessions_dir / f'rollout-2026-12-03T10-00-00-{CODEX_SID}.jsonl'
        _write_jsonl(rollout, [
            {'timestamp': '2026-12-03T02:00:00Z', 'type': 'turn_context', 'payload': {'model': 'gpt-6.2-sol', 'effort': 'high'}},
            {
                'timestamp': '2026-12-03T02:00:05Z', 'type': 'event_msg',
                'payload': {
                    'type': 'token_count',
                    'info': {
                        'total_token_usage': {'input_tokens': 85695, 'cached_input_tokens': 71808, 'output_tokens': 188, 'total_tokens': 85883},
                        'last_token_usage': {'input_tokens': 28794, 'cached_input_tokens': 28544, 'output_tokens': 73, 'total_tokens': 28867},
                        'model_context_window': 475000,
                    },
                },
            },
            {'timestamp': '2026-12-03T02:01:00Z', 'type': 'compacted', 'payload': {'message': ''}},
            # Codex logs a zeroed token_count right after compaction; positive context_tokens must be preserved until next turn.
            {
                'timestamp': '2026-12-03T02:01:01Z', 'type': 'event_msg',
                'payload': {
                    'type': 'token_count',
                    'info': {
                        'total_token_usage': {'input_tokens': 85695, 'cached_input_tokens': 71808, 'output_tokens': 188, 'total_tokens': 85883},
                        'last_token_usage': {'input_tokens': 0, 'cached_input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0},
                        'model_context_window': 475000,
                    },
                },
            },
        ])
        board = _DummyCodexBoard(observed_since=1000.0)
        board.sessions[CODEX_SID] = {'session_id': CODEX_SID, 'provider': 'codex', 'status': 'running'}
        codex_watch.poll_rollouts_once(board)

        task = board.sessions[CODEX_SID]
        # Must equal input_tokens (28794), NOT input_tokens + cached_input_tokens (57338).
        self.assertEqual(task['context_tokens'], 28794)
        self.assertEqual(task['context_limit'], 475000)
        self.assertEqual(task['compaction_count'], 1)
        expected_comp_ts = codex_transcript.rollout_time('2026-12-03T02:01:00Z')
        self.assertAlmostEqual(task['last_compaction_at'], expected_comp_ts, places=3)

        # Append a second compaction + post-compaction smaller turn context.
        with rollout.open('a', encoding='utf-8') as out:
            for rec in (
                {'timestamp': '2026-12-03T02:05:00Z', 'type': 'compacted', 'payload': {}},
                {
                    'timestamp': '2026-12-03T02:05:10Z', 'type': 'event_msg',
                    'payload': {
                        'type': 'token_count',
                        'info': {
                            'total_token_usage': {'input_tokens': 120000, 'cached_input_tokens': 90000, 'output_tokens': 300, 'total_tokens': 120300},
                            'last_token_usage': {'input_tokens': 18500, 'cached_input_tokens': 15000, 'output_tokens': 112, 'total_tokens': 18612},
                            'model_context_window': 475000,
                        },
                    },
                },
            ):
                out.write(json.dumps(rec) + '\n')

        codex_watch.poll_rollouts_once(board)
        self.assertEqual(task['context_tokens'], 18500)
        self.assertEqual(task['compaction_count'], 2)
        self.assertAlmostEqual(
            task['last_compaction_at'],
            codex_transcript.rollout_time('2026-12-03T02:05:00Z'),
            places=3,
        )

    def test_codex_context_limit_fallbacks_when_model_context_window_absent(self):
        r_gpt5 = self.sessions_dir / f'rollout-2026-12-03T11-00-00-{CODEX_SID}.jsonl'
        _write_jsonl(r_gpt5, [
            {'timestamp': '2026-12-03T03:00:00Z', 'type': 'turn_context', 'payload': {'model': 'gpt-5.3-codex'}},
            {
                'timestamp': '2026-12-03T03:00:02Z', 'type': 'event_msg',
                'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 12000, 'cached_input_tokens': 8000}}},
            },
        ])
        r_unknown = self.sessions_dir / f'rollout-2026-12-03T11-05-00-{CODEX_CHILD}.jsonl'
        _write_jsonl(r_unknown, [
            {
                'timestamp': '2026-12-03T03:05:02Z', 'type': 'event_msg',
                'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 4321}}},
            },
        ])
        board = _DummyCodexBoard(observed_since=1000.0)
        board.sessions[CODEX_SID] = {'session_id': CODEX_SID, 'provider': 'codex', 'status': 'completed'}
        board.sessions[CODEX_CHILD] = {'session_id': CODEX_CHILD, 'provider': 'codex', 'status': 'completed'}
        codex_watch.poll_rollouts_once(board)

        self.assertEqual(board.sessions[CODEX_SID]['context_tokens'], 12000)
        self.assertEqual(board.sessions[CODEX_SID]['context_limit'], 272000)
        self.assertEqual(board.sessions[CODEX_SID]['compaction_count'], 0)
        self.assertEqual(board.sessions[CODEX_CHILD]['context_tokens'], 4321)
        self.assertEqual(board.sessions[CODEX_CHILD]['context_limit'], 200000)

    def test_codex_transcript_backfills_restored_task_context_watermark(self):
        rollout = self.sessions_dir / f'rollout-2026-12-03T09-00-00-{CODEX_SID}.jsonl'
        _write_jsonl(rollout, [
            {'timestamp': '2026-12-03T01:00:00Z', 'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'hello'}]}},
            {'timestamp': '2026-12-03T01:00:05Z', 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 42000, 'cached_input_tokens': 30000}, 'model_context_window': 258400}}},
            {'timestamp': '2026-12-03T01:00:06Z', 'type': 'compacted', 'payload': {}},
            {'timestamp': '2026-12-03T01:00:10Z', 'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant', 'phase': 'final_answer', 'content': [{'type': 'output_text', 'text': 'done'}]}},
        ])
        board = _DummyCodexBoard(observed_since=9e9)
        board.sessions[CODEX_SID] = {'session_id': CODEX_SID, 'provider': 'codex', 'status': 'completed'}
        board.rollout_paths[CODEX_SID] = rollout
        tr = codex_transcript._read_codex_transcript(board, CODEX_SID)
        self.assertEqual(len(tr['messages']), 2)
        self.assertEqual(board.sessions[CODEX_SID]['context_tokens'], 42000)
        self.assertEqual(board.sessions[CODEX_SID]['context_limit'], 258400)
        self.assertEqual(board.sessions[CODEX_SID]['compaction_count'], 1)

    def test_codex_transcript_backfills_zero_compactions_without_overwriting_existing_count(self):
        rollout = self.sessions_dir / f'rollout-2026-12-03T09-00-00-{CODEX_SID}.jsonl'
        _write_jsonl(rollout, [{
            'timestamp': '2026-12-03T01:00:05Z',
            'type': 'event_msg',
            'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 42000}}},
        }])

        for existing, expected in (({}, 0), ({'compaction_count': 2}, 2)):
            with self.subTest(existing=existing):
                board = _DummyCodexBoard(observed_since=9e9)
                task = {'session_id': CODEX_SID, 'provider': 'codex', 'status': 'completed', **existing}
                board.sessions[CODEX_SID] = task
                board.rollout_paths[CODEX_SID] = rollout

                codex_transcript._read_codex_transcript(board, CODEX_SID)

                self.assertEqual(task['context_tokens'], 42000)
                self.assertEqual(task['compaction_count'], expected)

    def test_codex_uncompacted_cli_child_updates_root_context_and_preserves_compactions(self):
        root_rollout = self.sessions_dir / f'rollout-2026-12-03T10-00-00-{CODEX_SID}.jsonl'
        child_rollout = self.sessions_dir / f'rollout-2026-12-03T10-05-00-{CODEX_CHILD}.jsonl'
        _write_jsonl(root_rollout, [
            {'timestamp': '2026-12-03T02:00:00Z', 'type': 'compacted', 'payload': {}},
            {'timestamp': '2026-12-03T02:00:05Z', 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 50000}, 'model_context_window': 475000}}},
        ])
        _write_jsonl(child_rollout, [
            {'timestamp': '2026-12-03T02:05:05Z', 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 78000, 'cached_input_tokens': 60000}, 'model_context_window': 475000}}},
        ])
        import os
        os.utime(root_rollout, (1000.0, 1000.0))
        os.utime(child_rollout, (2000.0, 2000.0))
        cli_continuations.bind_child(CODEX_SID, 'codex', CODEX_CHILD, fork_msg_count=0, app_anchor_count=0, mode='fork')

        board = _DummyCodexBoard(observed_since=500.0)
        board.sessions[CODEX_SID] = {'session_id': CODEX_SID, 'provider': 'codex', 'status': 'running'}
        codex_watch.poll_rollouts_once(board)

        self.assertNotIn(CODEX_CHILD, board.sessions)
        self.assertEqual(board.sessions[CODEX_SID]['context_tokens'], 78000)
        self.assertEqual(board.sessions[CODEX_SID]['context_limit'], 475000)
        self.assertEqual(board.sessions[CODEX_SID]['compaction_count'], 1)

    def test_codex_root_poll_preserves_cli_child_compactions(self):
        root_rollout = self.sessions_dir / f'rollout-2026-12-03T10-00-00-{CODEX_SID}.jsonl'
        child_rollout = self.sessions_dir / f'rollout-2026-12-03T10-05-00-{CODEX_CHILD}.jsonl'
        _write_jsonl(root_rollout, [{
            'timestamp': '2026-12-03T02:00:05Z',
            'type': 'event_msg',
            'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 50000}}},
        }])
        board = _DummyCodexBoard(observed_since=500.0)
        task = {'session_id': CODEX_SID, 'provider': 'codex', 'status': 'running'}
        board.sessions[CODEX_SID] = task
        codex_watch.poll_rollouts_once(board)
        self.assertEqual(task['compaction_count'], 0)

        _write_jsonl(child_rollout, [
            {'timestamp': '2026-12-03T02:05:00Z', 'type': 'compacted', 'payload': {}},
            {'timestamp': '2026-12-03T02:05:05Z', 'type': 'event_msg',
             'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 78000}}}},
        ])
        cli_continuations.bind_child(CODEX_SID, 'codex', CODEX_CHILD, fork_msg_count=0, app_anchor_count=0, mode='fork')
        codex_watch.poll_rollouts_once(board)
        self.assertEqual(task['context_tokens'], 78000)
        self.assertEqual(task['compaction_count'], 1)

        with root_rollout.open('a', encoding='utf-8') as out:
            out.write(json.dumps({
                'timestamp': '2026-12-03T02:10:05Z',
                'type': 'event_msg',
                'payload': {'type': 'token_count', 'info': {'last_token_usage': {'input_tokens': 92000}}},
            }) + '\n')
        codex_watch.poll_rollouts_once(board)
        self.assertEqual(task['context_tokens'], 92000)
        self.assertEqual(task['compaction_count'], 1)


class ClaudeContextWatermarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tatai-claude-ctx-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.projects = self.root / 'projects'
        (self.projects / '-work-proj').mkdir(parents=True)
        self.transcript = self.projects / '-work-proj' / f'{CLAUDE_NATIVE}.jsonl'
        for target, name, value in (
            (session_hosts, 'DATA_DIR', self.root),
            (session_hosts, 'DB', self.root / 'hosts.sqlite3'),
            (claude_hook_dispatch, 'PROJECTS_DIR', self.projects),
            (claude_sessions, 'PROJECTS_DIR', self.projects),
            (paths, 'DATA_DIR', self.root),
            (paths, 'CLAUDE_USAGE_PATH', self.root / 'claude-plan-usage.json'),
            (claude_statusline, 'trigger_background_sample', lambda *a, **k: False),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        claude_sessions._paths.clear()
        cli_continuations._invalidate_cache()

    def test_claude_turn_metrics_summary_computes_context_limit_and_dedups_compactions(self):
        _write_jsonl(self.transcript, [
            {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-12-03T01:00:00Z', 'message': {'role': 'user', 'content': 'first'}},
            {
                'type': 'assistant', 'timestamp': '2026-12-03T01:00:10Z',
                'message': {
                    'id': 'm1', 'model': 'claude-opus-4-6[1m]',
                    'content': [{'type': 'text', 'text': 'step 1'}],
                    'usage': {'input_tokens': 1200, 'cache_read_input_tokens': 48000, 'cache_creation_input_tokens': 800, 'output_tokens': 300},
                },
            },
            # Modern Claude Code emits compact_boundary immediately followed by isCompactSummary for one compaction.
            {'type': 'system', 'subtype': 'compact_boundary', 'timestamp': '2026-12-03T01:01:00Z'},
            {
                'type': 'user', 'isCompactSummary': True, 'isVisibleInTranscriptOnly': True, 'timestamp': '2026-12-03T01:01:01Z',
                'message': {'role': 'user', 'content': 'This session is being continued from a previous conversation that ran out of context.'},
            },
            # Sidechain compaction must be ignored.
            {'type': 'user', 'isSidechain': True, 'isCompactSummary': True, 'timestamp': '2026-12-03T01:01:02Z', 'message': {'role': 'user', 'content': 'sidechain'}},
            # Non-compact system record must not be counted.
            {'type': 'system', 'subtype': 'turn_duration', 'durationMs': 5000, 'timestamp': '2026-12-03T01:01:03Z'},
            {
                'type': 'assistant', 'timestamp': '2026-12-03T01:02:00Z',
                'message': {
                    'id': 'm2', 'model': 'claude-opus-4-6[1m]',
                    'content': [{'type': 'text', 'text': 'step 2'}],
                    'usage': {'input_tokens': 500, 'cache_read_input_tokens': 25000, 'cache_creation_input_tokens': 1500, 'output_tokens': 400},
                },
            },
            # Standalone legacy isCompactSummary without compact_boundary counts as a 2nd compaction.
            {
                'type': 'user', 'isCompactSummary': True, 'isVisibleInTranscriptOnly': True, 'timestamp': '2026-12-03T01:03:00Z',
                'message': {'role': 'user', 'content': 'summary 2'},
            },
            # <synthetic> zero-usage record must NOT overwrite context_tokens or model.
            {
                'type': 'assistant', 'timestamp': '2026-12-03T01:03:05Z',
                'message': {
                    'id': 'm_syn', 'model': '<synthetic>',
                    'content': [{'type': 'text', 'text': 'rate limit reached'}],
                    'usage': {'input_tokens': 0, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0, 'output_tokens': 0},
                },
            },
        ])
        summary = claude_sessions.turn_metrics_summary(self.transcript)
        # Latest real assistant prompt context: 500 + 25000 + 1500 = 27000 (excludes output_tokens=400).
        self.assertEqual(summary['context_tokens'], 27000)
        self.assertEqual(summary['context_limit'], 1_000_000)
        self.assertEqual(summary['compaction_count'], 2)
        self.assertAlmostEqual(
            summary['last_compaction_at'],
            codex_transcript.rollout_time('2026-12-03T01:03:00Z'),
            places=3,
        )
        # turn_stats preserves backwards-compatible exact keys only.
        stats = claude_sessions.turn_stats(self.transcript)
        self.assertEqual(set(stats.keys()), {'model', 'last_turn_tokens'})

    def test_claude_standard_window_is_200k_and_hook_propagates_to_board_session(self):
        board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        board.token = 'tok'
        thread = threading.Thread(target=board.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (board.shutdown(), board.server_close(), thread.join(timeout=2)))

        sid = session_hosts.canonical('claude', CLAUDE_NATIVE)
        _write_jsonl(self.transcript, [
            {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-12-03T04:00:00Z', 'message': {'role': 'user', 'content': 'inspect'}},
            {
                'type': 'assistant', 'timestamp': '2026-12-03T04:00:05Z',
                'message': {
                    'id': 'm1', 'model': 'claude-sonnet-4-5',
                    'content': [{'type': 'text', 'text': 'ok'}],
                    'usage': {'input_tokens': 3000, 'cache_read_input_tokens': 17000, 'cache_creation_input_tokens': 1000, 'output_tokens': 250},
                },
            },
            {'type': 'system', 'subtype': 'compact_boundary', 'timestamp': '2026-12-03T04:00:06Z'},
        ])

        def post_hook(payload):
            body = json.dumps(payload).encode('utf-8')
            conn = http.client.HTTPConnection('127.0.0.1', board.server_port, timeout=3)
            try:
                conn.request('POST', '/internal/claude-hooks', body=body, headers={
                    'Host': '127.0.0.1',
                    'Content-Type': 'application/json',
                    'X-Board-Token': 'tok',
                })
                resp = conn.getresponse()
                data = json.loads(resp.read().decode('utf-8'))
                return resp.status, data
            finally:
                conn.close()

        st1, _ = post_hook({
            'hook_event_name': 'UserPromptSubmit',
            'session_id': CLAUDE_NATIVE,
            'cwd': '/work/proj',
            'prompt': 'inspect',
            'transcript_path': str(self.transcript),
        })
        self.assertEqual(st1, 200)
        st2, _ = post_hook({
            'hook_event_name': 'PostToolUse',
            'session_id': CLAUDE_NATIVE,
            'cwd': '/work/proj',
            'tool_name': 'Read',
            'transcript_path': str(self.transcript),
        })
        self.assertEqual(st2, 200)
        task = board.sessions[sid]
        self.assertEqual(task['context_tokens'], 21000)
        self.assertEqual(task['context_limit'], 200_000)
        self.assertEqual(task['compaction_count'], 1)
        self.assertAlmostEqual(
            task['last_compaction_at'],
            codex_transcript.rollout_time('2026-12-03T04:00:06Z'),
            places=3,
        )

        # Verify Stop on active CLI runner also propagates context fields onto board.sessions[sid].
        with board.lock:
            board.followups[sid] = {
                'provider': 'claude',
                'status': 'running',
                'bridge': cli_turn_runner.CliTurnRunner(
                    'claude', root_session_id=sid, cwd='/work/proj', command=['true'], env={},
                    target_native_id=CLAUDE_NATIVE, clean_prompt='inspect', turn_id='t1',
                ),
            }
        with self.transcript.open('a', encoding='utf-8') as out:
            out.write(json.dumps({
                'type': 'assistant', 'timestamp': '2026-12-03T04:00:10Z',
                'message': {
                    'id': 'm2', 'model': 'claude-sonnet-4-5',
                    'content': [{'type': 'text', 'text': 'final'}],
                    'usage': {'input_tokens': 4000, 'cache_read_input_tokens': 20000, 'cache_creation_input_tokens': 0, 'output_tokens': 120},
                },
            }) + '\n')
        st3, _ = post_hook({
            'hook_event_name': 'Stop',
            'session_id': CLAUDE_NATIVE,
            'cwd': '/work/proj',
            'cli_runner': True,
            'transcript_path': str(self.transcript),
        })
        self.assertEqual(st3, 200)
        self.assertEqual(board.sessions[sid]['context_tokens'], 24000)


class TeamContextInheritanceHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='tatai-team-ctx-')
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        for p in (
            patch.object(paths, 'DATA_DIR', self.folder),
            patch.object(paths, 'READ_MARKERS_FILE', self.folder / 'read-markers.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.folder / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.folder / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.folder / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.folder / 'uploads' / '.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.folder),
            patch.object(session_hosts, 'DB', self.folder / 'hosts.sqlite3'),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(session_hosts, 'owner', return_value={'provider': 'codex'}),
            patch.object(session_hosts, 'status', return_value={}),
            patch.object(core_board, 'observation_boundary', return_value=1.0),
            patch.object(web_routes, 'relay_health', return_value={'connected': False}),
            patch.object(web_routes, 'relay_connected', return_value=False),
            patch.object(web_routes, 'read_enabled', return_value=False),
            patch.object(followup_handlers, 'read_enabled', return_value=False),
            patch.object(claude_handlers, 'read_enabled', return_value=False),
            patch.object(antigravity_handlers, 'read_enabled', return_value=False),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(lambda: (self.board.shutdown(), self.board.server_close(), self.thread.join(timeout=2)))

    def _get_sessions(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            conn.request('GET', '/api/sessions', headers={'Origin': f'http://127.0.0.1:{self.port}'})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode('utf-8'))
            return {row['session_id']: row for row in data['sessions']}
        finally:
            conn.close()

    def test_team_top_level_inherits_active_worker_across_hosts_and_falls_back_when_idle(self):
        preset = teams.daily_dev_preset()
        teams.enable_team_session(TEAM_SID, preset, data_dir=self.folder)
        coord_id = preset.get('coordinator_role') or 'planner'
        # Bind coordinator (Claude), coder (Antigravity), code-reviewer (Codex)
        teams.bind_worker_session(TEAM_SID, coord_id, CLAUDE_WORKER_SID, 'claude', CLAUDE_WORKER_SID, data_dir=self.folder)
        teams.bind_worker_session(TEAM_SID, 'coder', AGY_WORKER_SID, 'antigravity', AGY_WORKER_SID, data_dir=self.folder)
        teams.bind_worker_session(TEAM_SID, 'code-reviewer', CODEX_WORKER_SID, 'codex', CODEX_WORKER_SID, data_dir=self.folder)

        with self.board.lock:
            # Top-level session has stale pre-handoff stats from coordinator
            self.board.sessions[TEAM_SID] = {
                'session_id': TEAM_SID, 'provider': 'claude', 'title': '多智能体协作任务',
                'status': 'running', 'created_by_board': True, 'updated_at': 100.0, 'last_activity_at': 100.0,
                'context_tokens': 35000, 'context_limit': 200000, 'compaction_count': 2, 'last_compaction_at': 90.0,
            }
            self.board.sessions[CLAUDE_WORKER_SID] = {
                'session_id': CLAUDE_WORKER_SID, 'provider': 'claude', 'is_team_worker': True,
                'context_tokens': 48000, 'context_limit': 1_000_000, 'compaction_count': 1, 'last_compaction_at': 95.0,
            }
            self.board.sessions[AGY_WORKER_SID] = {
                'session_id': AGY_WORKER_SID, 'provider': 'antigravity', 'is_team_worker': True,
                'context_tokens': 160000, 'context_limit': 512000, 'compaction_count': 0,
            }
            self.board.sessions[CODEX_WORKER_SID] = {
                'session_id': CODEX_WORKER_SID, 'provider': 'codex', 'is_team_worker': True,
                'context_tokens': 210000, 'context_limit': 475000, 'compaction_count': 3, 'last_compaction_at': 150.0,
            }

        # 1. Running Antigravity worker overrides stale coordinator context & clears stale last_compaction_at.
        teams.update_team_state(TEAM_SID, status='running', active_role_id='coder', active_worker_sid=AGY_WORKER_SID, data_dir=self.folder)
        row = self._get_sessions()[TEAM_SID]
        self.assertEqual(row['context_tokens'], 160000)
        self.assertEqual(row['context_limit'], 512000)
        self.assertEqual(row['compaction_count'], 0)
        self.assertNotIn('last_compaction_at', row)
        self.assertEqual(row['context_source_role'], 'coder')

        # 2. Running Codex worker inherits Codex watermark cleanly.
        teams.update_team_state(TEAM_SID, status='running', active_role_id='code-reviewer', active_worker_sid=CODEX_WORKER_SID, data_dir=self.folder)
        row = self._get_sessions()[TEAM_SID]
        self.assertEqual(row['context_tokens'], 210000)
        self.assertEqual(row['context_limit'], 475000)
        self.assertEqual(row['compaction_count'], 3)
        self.assertEqual(row['last_compaction_at'], 150.0)
        self.assertEqual(row['context_source_role'], 'code-reviewer')

        # 3. Running Claude worker (bound to coord) inherits Claude watermark.
        teams.update_team_state(TEAM_SID, status='running', active_role_id=coord_id, active_worker_sid=CLAUDE_WORKER_SID, data_dir=self.folder)
        row = self._get_sessions()[TEAM_SID]
        self.assertEqual(row['context_tokens'], 48000)
        self.assertEqual(row['context_limit'], 1_000_000)
        self.assertEqual(row['compaction_count'], 1)
        self.assertEqual(row['context_source_role'], coord_id)

        # 4. When idle, falls back to coordinator's bound worker.
        teams.update_team_state(TEAM_SID, status='idle', active_role_id=None, active_worker_sid=None, data_dir=self.folder)
        row = self._get_sessions()[TEAM_SID]
        self.assertEqual(row['context_tokens'], 48000)
        self.assertEqual(row['context_limit'], 1_000_000)
        self.assertEqual(row['context_source_role'], coord_id)

    def test_upgraded_in_place_session_keeps_own_watermark_when_idle(self):
        preset = teams.daily_dev_preset()
        teams.enable_team_session(TEAM_SID, preset, data_dir=self.folder)
        coord_id = preset.get('coordinator_role') or 'planner'
        # Coordinator bound in-place to TEAM_SID itself.
        teams.bind_worker_session(TEAM_SID, coord_id, TEAM_SID, 'codex', TEAM_SID, data_dir=self.folder)
        teams.update_team_state(TEAM_SID, status='idle', active_role_id=None, active_worker_sid=None, data_dir=self.folder)
        with self.board.lock:
            self.board.sessions[TEAM_SID] = {
                'session_id': TEAM_SID, 'provider': 'codex', 'title': '原会话升级团队',
                'status': 'completed', 'created_by_board': True, 'updated_at': 100.0, 'last_activity_at': 100.0,
                'context_tokens': 77000, 'context_limit': 475000, 'compaction_count': 1, 'last_compaction_at': 80.0,
            }
        row = self._get_sessions()[TEAM_SID]
        self.assertEqual(row['context_tokens'], 77000)
        self.assertEqual(row['context_limit'], 475000)
        self.assertEqual(row['compaction_count'], 1)

    def test_parallel_active_roles_selects_nonzero_context_and_aggregates_activity(self):
        preset = teams.daily_dev_preset()
        teams.enable_team_session(TEAM_SID, preset, data_dir=self.folder)
        coord_id = preset.get('coordinator_role') or 'lead'
        teams.bind_worker_session(TEAM_SID, coord_id, CLAUDE_WORKER_SID, 'claude', CLAUDE_WORKER_SID, data_dir=self.folder)
        teams.bind_worker_session(TEAM_SID, 'researcher', AGY_WORKER_SID, 'antigravity', AGY_WORKER_SID, data_dir=self.folder)
        teams.bind_worker_session(TEAM_SID, 'reviewer', CODEX_WORKER_SID, 'codex', CODEX_WORKER_SID, data_dir=self.folder)

        with self.board.lock:
            self.board.sessions[TEAM_SID] = {
                'session_id': TEAM_SID, 'provider': 'claude', 'title': '并行团队聚合测试',
                'status': 'running', 'created_by_board': True, 'updated_at': 100.0, 'last_activity_at': 100.0,
                'context_tokens': 35000, 'context_limit': 200000, 'compaction_count': 2, 'last_compaction_at': 90.0,
            }
            self.board.sessions[CLAUDE_WORKER_SID] = {
                'session_id': CLAUDE_WORKER_SID, 'provider': 'claude', 'is_team_worker': True,
                'context_tokens': 48000, 'context_limit': 1_000_000, 'compaction_count': 1, 'last_compaction_at': 95.0,
            }
            # active_roles[0] is still initializing (context_tokens=0) and older activity
            self.board.sessions[AGY_WORKER_SID] = {
                'session_id': AGY_WORKER_SID, 'provider': 'antigravity', 'is_team_worker': True,
                'context_tokens': 0, 'context_limit': 512000, 'updated_at': 120.0, 'last_activity_at': 120.0,
                'subagent_activity_at': 125.0,
                'active_subagents': [
                    {'id': 'sub-a1', 'name': '调研子代理1', 'updated_at': 125.0},
                    {'id': 'sub-a2', 'name': '调研子代理2', 'updated_at': 122.0},
                    {'id': 'sub-dup', 'name': '重复旧条', 'updated_at': 110.0},
                ],
            }
            # active_roles[1] already has positive context, fresher activity, and additional subagents
            self.board.sessions[CODEX_WORKER_SID] = {
                'session_id': CODEX_WORKER_SID, 'provider': 'codex', 'is_team_worker': True,
                'context_tokens': 210000, 'context_limit': 475000, 'compaction_count': 3, 'last_compaction_at': 150.0,
                'updated_at': 310.0, 'last_activity_at': 320.0, 'subagent_activity_at': 330.0,
                'active_subagents': [
                    {'id': 'sub-dup', 'name': '重复新条', 'updated_at': 335.0},
                    {'id': 'sub-b1', 'name': '审查子代理1', 'updated_at': 330.0},
                    {'id': 'sub-b2', 'name': '审查子代理2', 'updated_at': 320.0},
                    {'id': 'sub-b3', 'name': '审查子代理3', 'updated_at': 315.0},
                    {'id': 'sub-b4', 'name': '审查子代理4', 'updated_at': 305.0},
                ],
            }
            self.board.followups[CODEX_WORKER_SID] = {'status': 'running', 'updated_at': 340.0}

        teams.update_team_state(
            TEAM_SID,
            status='running',
            active_role_id='researcher',
            active_worker_sid=AGY_WORKER_SID,
            active_roles=[
                {'role_id': 'researcher', 'worker_sid': AGY_WORKER_SID},
                {'role_id': 'reviewer', 'worker_sid': CODEX_WORKER_SID},
            ],
            data_dir=self.folder,
        )
        row = self._get_sessions()[TEAM_SID]
        # Context falls forward to active_roles[1] instead of stale coordinator
        self.assertEqual(row['context_tokens'], 210000)
        self.assertEqual(row['context_limit'], 475000)
        self.assertEqual(row['compaction_count'], 3)
        self.assertEqual(row['last_compaction_at'], 150.0)
        self.assertEqual(row['context_source_role'], 'reviewer')
        # Live activity timestamps & subagents aggregate across both parallel workers (deduped & capped at 6)
        self.assertEqual(row['last_activity_at'], 340.0)
        self.assertEqual(row['updated_at'], 340.0)
        self.assertEqual(row['subagent_activity_at'], 330.0)
        subs = row['active_subagents']
        self.assertEqual(len(subs), 6)
        self.assertEqual([s['id'] for s in subs], ['sub-dup', 'sub-b1', 'sub-b2', 'sub-b3', 'sub-b4', 'sub-a1'])
        self.assertEqual(subs[0]['name'], '重复新条')

        # Once active_roles[0] also reports positive context, head slot wins context while active_roles[1] still contributes activity
        with self.board.lock:
            self.board.sessions[AGY_WORKER_SID]['context_tokens'] = 160000
        row2 = self._get_sessions()[TEAM_SID]
        self.assertEqual(row2['context_tokens'], 160000)
        self.assertEqual(row2['context_limit'], 512000)
        self.assertEqual(row2['context_source_role'], 'researcher')
        self.assertEqual(row2['last_activity_at'], 340.0)

    def test_claude_1m_models_and_over_200k_context_report_1m_limit(self):
        self.assertEqual(claude_sessions._claude_context_limit('claude-opus-5-5'), 1_000_000)
        self.assertEqual(claude_sessions._claude_context_limit('claude-fable-5-2'), 1_000_000)
        self.assertEqual(claude_sessions._claude_context_limit('claude-sonnet-4-5'), 200_000)
        self.assertEqual(claude_sessions._claude_context_limit('claude-sonnet-4-5', 260_000), 1_000_000)

        p = self.folder / 'opus55.jsonl'
        _write_jsonl(p, [
            {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': '2026-12-15T01:00:00Z', 'message': {'role': 'user', 'content': 'hi'}},
            {
                'type': 'assistant', 'timestamp': '2026-12-15T01:00:05Z',
                'message': {
                    'id': 'm1', 'model': 'claude-opus-5-5',
                    'content': [{'type': 'text', 'text': 'ok'}],
                    'usage': {'input_tokens': 10, 'cache_read_input_tokens': 540000, 'cache_creation_input_tokens': 18000, 'output_tokens': 200},
                },
            },
        ])
        summary = claude_sessions.turn_metrics_summary(p)
        self.assertEqual(summary['context_tokens'], 558010)
        self.assertEqual(summary['context_limit'], 1_000_000)


if __name__ == '__main__':
    unittest.main()
