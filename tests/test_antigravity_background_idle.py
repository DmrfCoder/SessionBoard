"""TDD regression tests for Antigravity background idle & scheduled-turn final answers (Tatai)."""
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_sessions as agy_sessions
import session_hosts
from tatai import paths
from tatai.hosts.antigravity import transcript as agy_transcript


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')


def _create_summaries_db(gemini_home, app, summary_rows, parent_rows=()):
    app_dir = gemini_home / app
    app_dir.mkdir(parents=True, exist_ok=True)
    db_path = app_dir / 'conversation_summaries.db'
    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(db_path)
    con.execute('''CREATE TABLE conversation_summaries (
        conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
        last_modified_time TEXT, workspace_uris TEXT, status TEXT,
        agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
        not_fully_idle INT, killed INT, last_user_input_time TEXT,
        last_user_input_step_index INT)''')
    con.execute('CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL)')
    for row in summary_rows:
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', row)
    for cid, pid in parent_rows:
        con.execute('INSERT INTO conversation_parents VALUES (?,?)', (cid, pid))
    con.commit()
    con.close()


class TataiAntigravityBackgroundIdleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.gemini = self.root / '.gemini'
        self.workspace = self.root / 'eat-project'
        self.workspace.mkdir()
        self.ws_json = json.dumps([self.workspace.as_uri()])
        for target, attr, val in [
            (paths, 'DATA_DIR', self.data),
            (session_hosts, 'DATA_DIR', self.data),
            (session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            (agy_sessions, 'GEMINI_HOME', self.gemini),
        ]:
            p = patch.object(target, attr, val)
            p.start()
            self.addCleanup(p.stop)
        agy_sessions._paths.clear()
        self.addCleanup(agy_sessions._paths.clear)

    def _transcript_path(self, cid, app='antigravity', full=True):
        name = 'transcript_full.jsonl' if full else 'transcript.jsonl'
        return self.gemini / app / 'brain' / cid / '.system_generated' / 'logs' / name

    def _make_board(self):
        return SimpleNamespace(
            lock=threading.RLock(),
            transcript_lock=threading.RLock(),
            sessions={},
            transcripts={},
            rollout_paths={},
            claude_transcripts={},
            antigravity_transcripts={},
        )

    def test_f73f8573_scheduled_cron_expired_timer_manage_task_list_and_completed_subagent_orphan_settles_idle(self):
        root_id = '2b308c41-334c-4771-b7be-4c08d82f864d'
        sub_id = 'c118ead3-b323-43ea-a2fc-f5a63e9cb324'
        root_path = self._transcript_path(root_id)
        sub_path = self._transcript_path(sub_id)

        _write_jsonl(root_path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T01:20:00Z',
             'content': '<USER_REQUEST>\n建立每日巡检任务\n</USER_REQUEST>'},
            {'step_index': 858, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T01:27:40Z',
             'tool_calls': [{'name': 'schedule', 'args': {
                 'CronExpression': '30 23 * * *', 'IsDaemon': True, 'Prompt': '每日巡检',
             }}]},
            {'step_index': 860, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-11-23T01:28:19Z',
             'content': (
                 'Created At: 2026-11-22T17:28:19-08:00\n'
                 f'Tool is running as a background task with task id: {root_id}/task-860\n'
                 'Task Description: Cron: 30 23 * * *, Prompt: 每日巡检'
             )},
            {'step_index': 1332, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:35:58Z',
             'tool_calls': [{'name': 'schedule', 'args': {
                 'DurationSeconds': 180, 'Prompt': 'Subagent completion check', 'TimerCondition': 'any',
             }}]},
            {'step_index': 1333, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-11-26T07:37:56Z',
             'content': (
                 'Created At: 2026-11-25T23:37:56-08:00\n'
                 f'Tool is running as a background task with task id: {root_id}/task-1333\n'
                 'Task Description: Timer: 3m, Prompt: Subagent completion check'
             )},
            {'step_index': 1376, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:56:46Z',
             'content': '2026-11-26 巡检报告已完成。'},
            {'step_index': 1377, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-27T07:30:22Z',
             'content': (
                 'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
                 '<SYSTEM_MESSAGE>\n'
                 f'[Message] timestamp=2026-11-27T07:30:22Z sender={root_id}/task-860 '
                 'priority=MESSAGE_PRIORITY_HIGH content=【每日 15:30 北京时间 · 例行增长巡检】\n'
                 '</SYSTEM_MESSAGE>'
             )},
            {'step_index': 1383, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-27T07:34:54Z',
             'tool_calls': [{'name': 'schedule', 'args': {
                 'DurationSeconds': 180, 'Prompt': 'Subagent completion check', 'TimerCondition': 'any',
             }}]},
            {'step_index': 1384, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-11-27T07:35:23Z',
             'content': (
                 'Created At: 2026-11-26T23:35:23-08:00\n'
                 f'Tool is running as a background task with task id: {root_id}/task-1384\n'
                 'Task Description: Timer: 3m, Prompt: Subagent completion check'
             )},
            {'step_index': 1425, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-27T07:45:33Z',
             'tool_calls': [{'name': 'manage_task', 'args': {'Action': 'list'}}]},
            {'step_index': 1427, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-27T07:45:47Z',
             'content': (
                 'Created At: 2026-11-26T23:45:47-08:00\n'
                 'Completed At: 2026-11-26T23:45:51-08:00\n'
                 'You have 1 background task(s) currently running:\n'
                 + json.dumps([{
                     'taskId': f'{root_id}/task-860',
                     'toolName': 'schedule',
                     'toolSummary': 'cron (daily at 23:30)',
                     'description': 'Cron: 30 23 * * *, Prompt: 每日巡检',
                 }], ensure_ascii=False)
             )},
            {'step_index': 1428, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-27T07:45:51Z',
             'content': '已完成 2026-11-27 例行增长运营巡检与内容上新。'},
        ])

        _write_jsonl(sub_path, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT',
             'created_at': '2026-11-27T07:31:00Z', 'content': 'Collect daily telemetry'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-27T07:36:07Z',
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'find /Users/jingang -name python3'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-11-27T07:36:12Z',
             'content': (
                 'Created At: 2026-11-26T23:36:12-08:00\n'
                 f'Tool is running as a background task with task id: {sub_id}/task-29\n'
                 'Task Description: find /Users/jingang -name python3'
             )},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-27T07:40:53Z',
             'tool_calls': [{'name': 'send_message', 'args': {'Message': 'Completed telemetry collection'}}]},
            {'step_index': 6, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-27T07:41:07Z',
             'content': f'Created At: 2026-11-26T23:41:07-08:00\nMessage sent to "{root_id}".'},
            {'step_index': 7, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-27T07:41:09Z',
             'content': 'Completed the read-only daily growth telemetry collection.'},
        ])

        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'eat · 运营推广', '', 1429, '2026-11-27 07:45:51+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 01:20:00+00:00', 0),
            (sub_id, 'Telemetry', '', 8, '2026-11-27 07:41:09+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'self', root_id, 1, 1, 0, '0001-01-01 00:00:00+00:00', -1),
        ])

        now = agy_sessions._parse_timestamp('2026-11-27T07:52:00Z')
        self.assertFalse(agy_sessions.has_active_background_task(root_path, now=now))
        self.assertFalse(agy_sessions.has_active_background_task(sub_path, now=now, is_subagent=True))
        self.assertFalse(agy_sessions.conversation_has_active_background_work(
            root_id, transcript_path=root_path, gemini_home=self.gemini, now=now,
        ))
        with patch.object(agy_sessions.time, 'time', return_value=now):
            sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        by_id = {s['native_session_id']: s for s in sessions}
        self.assertFalse(by_id[root_id]['running'])
        self.assertTrue(by_id[root_id]['idle'])
        self.assertEqual(by_id[root_id]['active_subagents'], [])

    def test_one_shot_timer_expiry_manage_task_list_and_cross_turn_pruning(self):
        root_id = '66666666-6666-4666-8666-666666666666'
        tpath = self._transcript_path(root_id)
        t0_iso = '2026-11-27T07:00:00Z'
        t0 = agy_sessions._parse_timestamp(t0_iso)

        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nWait 3m\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [{'name': 'schedule', 'args': {'DurationSeconds': 180, 'Prompt': 'check', 'TimerCondition': 'any'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-1\nTask Description: Timer: 3m, Prompt: check'},
        ])
        self.assertTrue(agy_sessions.has_active_background_task(tpath, now=t0 + 120))
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 211))

        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nRun job\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"job"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-12'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-27T07:01:00Z',
             'tool_calls': [{'name': 'manage_task', 'args': {'Action': 'list'}}]},
            {'step_index': 4, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'created_at': '2026-11-27T07:01:01Z',
             'content': 'No background tasks are currently running.'},
        ])
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 90))

        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nTurn 1\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"hung_cmd"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-20'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-27T07:01:00Z',
             'content': 'Turn 1 done without waiting.'},
            {'step_index': 4, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': '2026-11-27T07:05:00Z',
             'content': '<USER_REQUEST>\nTurn 2\n</USER_REQUEST>'},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-27T07:05:10Z',
             'content': 'Turn 2 answer.'},
        ])
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 360))

    def test_subagent_bg_task_after_or_without_send_message_keeps_root_running_and_active(self):
        root_id = '77777777-7777-4777-8777-777777777777'
        sub_after_id = '77777777-7777-4777-8777-777777777778'
        sub_no_send_id = '77777777-7777-4777-8777-777777777779'
        t0_iso = '2026-11-27T08:00:00Z'
        now = agy_sessions._parse_timestamp('2026-11-27T08:02:00Z')

        _write_jsonl(self._transcript_path(root_id), [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nDelegate work\n</USER_REQUEST>'},
        ])
        sub_after_path = self._transcript_path(sub_after_id)
        _write_jsonl(sub_after_path, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT', 'created_at': t0_iso, 'content': 'Worker'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [{'name': 'send_message', 'args': {'Message': 'Starting build'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'created_at': t0_iso,
             'content': f'Message sent to "{root_id}".'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-27T08:00:30Z',
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"xcodebuild test"'}}]},
            {'step_index': 4, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': '2026-11-27T08:00:35Z',
             'content': f'Tool is running as a background task with task id: {sub_after_id}/task-4'},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-27T08:00:36Z',
             'content': 'Waiting for xcodebuild test to finish.'},
        ])
        sub_no_send_path = self._transcript_path(sub_no_send_id)
        _write_jsonl(sub_no_send_path, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT', 'created_at': t0_iso, 'content': 'Worker 2'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-27T08:00:40Z',
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"pytest"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': '2026-11-27T08:00:45Z',
             'content': f'Tool is running as a background task with task id: {sub_no_send_id}/task-2'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-27T08:00:46Z',
             'content': 'Waiting for pytest.'},
        ])

        for cid, name, path in (
            (sub_after_id, 'builder', sub_after_path),
            (sub_no_send_id, 'tester', sub_no_send_path),
        ):
            _create_summaries_db(self.gemini, 'antigravity', [
                (root_id, 'Delegate work', '', 2, '2026-11-27 08:01:00+00:00', self.ws_json,
                 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-27 08:00:00+00:00', 0),
                (cid, name, '', 6, '2026-11-27 08:01:00+00:00', self.ws_json,
                 'CASCADE_RUN_STATUS_IDLE', name, root_id, 1, 1, 0, '0001-01-01 00:00:00+00:00', -1),
            ])
            self.assertTrue(agy_sessions.has_active_background_task(path, now=now, is_subagent=True))
            with patch.object(agy_sessions.time, 'time', return_value=now):
                sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
            by_id = {s['native_session_id']: s for s in sessions}
            self.assertTrue(by_id[root_id]['running'], f'Expected running=True for {name}')
            self.assertEqual([s['name'] for s in by_id[root_id]['active_subagents']], [name])

    def test_tatai_read_antigravity_transcript_incremental_multi_day_cron_final_answers(self):
        board = self._make_board()
        root_id = 'ffff1111-bbbb-4ccc-8ddd-eeeeeeee0002'
        sid = session_hosts.register('antigravity', root_id, str(self.workspace))
        tpath = self._transcript_path(root_id)
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'native_session_id': root_id, 'status': 'completed',
        }
        board.antigravity_transcripts[sid] = str(tpath)

        day1_rows = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-25T07:00:00Z', 'content': '<USER_REQUEST>\n每日增长巡检\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-25T07:01:00Z',
             'tool_calls': [{'name': 'schedule', 'args': {
                 'CronExpression': '30 23 * * *', 'IsDaemon': True, 'Prompt': '每日巡检',
             }}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-11-25T07:01:05Z',
             'content': f'Tool is running as a background task with task id: {root_id}/task-860\nTask Description: Cron: 30 23 * * *, Prompt: 每日巡检'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-25T07:10:00Z', 'content': 'Day 1 巡检报告已完成。'},
        ]
        _write_jsonl(tpath, day1_rows)
        r1 = agy_transcript.read_antigravity_transcript(board, sid)
        self.assertEqual([m['phase'] for m in r1['messages']], [None, 'commentary', 'final_answer'])
        self.assertTrue(all('turn_end' not in m for m in r1['messages']))

        # Day 2 cron wakes up while running (open_turn=True)
        day2_running_rows = day1_rows + [
            {'step_index': 4, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-26T07:30:22Z',
             'content': (
                 'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
                 '<SYSTEM_MESSAGE>\n'
                 f'[Message] timestamp=2026-11-26T07:30:22Z sender={root_id}/task-860 '
                 'priority=MESSAGE_PRIORITY_HIGH content=【每日巡检】\n'
                 '</SYSTEM_MESSAGE>'
             )},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:31:00Z',
             'tool_calls': [{'name': 'run_command', 'args': {'toolSummary': '"Fetch metrics"'}}]},
        ]
        _write_jsonl(tpath, day2_running_rows)
        board.sessions[sid]['status'] = 'running'
        r2 = agy_transcript.read_antigravity_transcript(board, sid)
        self.assertEqual([m['phase'] for m in r2['messages']], [None, 'commentary', 'final_answer', 'commentary'])
        self.assertEqual(r2['messages'][2]['text'], 'Day 1 巡检报告已完成。')
        self.assertTrue(all('turn_end' not in m for m in r2['messages']))

        # Day 2 completes
        day2_done_rows = day2_running_rows + [
            {'step_index': 6, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:45:00Z', 'content': 'Day 2 巡检报告已完成。'},
        ]
        _write_jsonl(tpath, day2_done_rows)
        board.sessions[sid]['status'] = 'completed'
        r3 = agy_transcript.read_antigravity_transcript(board, sid)
        self.assertEqual(
            [m['phase'] for m in r3['messages']],
            [None, 'commentary', 'final_answer', 'commentary', 'final_answer'],
        )
        self.assertEqual(r3['messages'][2]['text'], 'Day 1 巡检报告已完成。')
        self.assertEqual(r3['messages'][4]['text'], 'Day 2 巡检报告已完成。')
        self.assertTrue(all('turn_end' not in m for m in r3['messages']))


if __name__ == '__main__':
    unittest.main()
