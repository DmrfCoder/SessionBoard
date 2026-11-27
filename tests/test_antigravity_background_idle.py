"""TDD regression tests for Antigravity Swarm swarm_wait / IsDaemon=True idle detection."""
import http.client
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_hook_dispatch as agy_dispatch
import antigravity_sessions as agy_sessions
import confirmation_gate
import server
import session_hosts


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


class AntigravityBackgroundIdleUnitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.gemini = self.root / '.gemini'
        self.workspace = self.root / 'eat-project'
        self.workspace.mkdir()
        self.ws_json = json.dumps([self.workspace.as_uri()])

    def _transcript_path(self, cid, app='antigravity', full=True):
        name = 'transcript_full.jsonl' if full else 'transcript.jsonl'
        return self.gemini / app / 'brain' / cid / '.system_generated' / 'logs' / name

    def test_swarm_wait_all_idle_children_reports_completed_and_reveals_final_answer(self):
        root_id = '332da222-af3e-426b-8d07-468d4316b4e7'
        child_ids = [
            ('8b3cdd16-686e-46ce-a3b3-b12bd746ca84', 'py-coder'),
            ('590577ea-cf88-4eb2-a0ec-55f1b043ae23', 'node-coder'),
            ('4f1ee2f3-b0e7-493d-a7c7-c38e0ae59369', 'monitor'),
            ('89a19328-86d9-4d5a-a011-d12901a94903', 'ios-coder'),
        ]
        tpath = self._transcript_path(root_id)
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T07:00:00Z',
             'content': '<USER_REQUEST>\neat问题优化\n</USER_REQUEST>'},
            {'step_index': 2987, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:05:44Z',
             'content': '已按你确认的 4 项决策一次完整落地，线上服务端 0.3.81 与 TestFlight 1.0.1 均已发布就绪。'},
            {'step_index': 2988, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-23T08:08:12Z',
             'content': '<SYSTEM_MESSAGE>\n[Message] sender=4f1ee2f3-b0e7-493d-a7c7-c38e0ae59369 content=[swarm] new board message #81\n</SYSTEM_MESSAGE>'},
            {'step_index': 2990, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:08:13Z',
             'tool_calls': [{'name': 'read_board', 'args': {'since': '80'}}]},
            {'step_index': 2996, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:09:11Z',
             'tool_calls': [{'name': 'post_message', 'args': {'text': '"@monitor [done] Delivered final report."'}}]},
            {'step_index': 2998, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:09:30Z',
             'tool_calls': [{'name': 'swarm_wait', 'args': {'mentions_only': 'true', 'since': '82'}}]},
            {'step_index': 2999, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-23T08:09:50Z',
             'content': 'Waiting for a message that calls on you by name, or on @all posted after #82.'},
        ])
        rows = [
            (root_id, 'eat问题优化', '', 3000, '2026-11-23 08:09:51+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 07:00:00+00:00', 0),
        ]
        for cid, agent_name in child_ids:
            rows.append((
                cid, '', '', 20, '2026-11-23 08:09:00+00:00', self.ws_json,
                'CASCADE_RUN_STATUS_IDLE', agent_name, root_id, 1, 0, 0, '0001-01-01 00:00:00+00:00', -1,
            ))
        _create_summaries_db(self.gemini, 'antigravity', rows)

        self.assertFalse(agy_sessions.has_active_background_task(tpath))
        self.assertFalse(agy_sessions.conversation_has_active_background_work(
            root_id, transcript_path=tpath, gemini_home=self.gemini,
        ))

        summaries, subagents = agy_sessions.desktop_summaries(gemini_home=self.gemini)
        self.assertIn(root_id, summaries)
        self.assertFalse(summaries[root_id]['running'])
        self.assertTrue(summaries[root_id]['idle'])
        for cid, _ in child_ids:
            self.assertIn(cid, subagents)

        sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        by_id = {s['native_session_id']: s for s in sessions}
        self.assertFalse(by_id[root_id]['running'])
        self.assertTrue(by_id[root_id]['idle'])

        raw_msgs, _ = agy_sessions.read_messages(tpath)
        phased = agy_sessions.with_phases(raw_msgs, open_turn=by_id[root_id]['running'])
        final_msgs = [m for m in phased if m['role'] == 'assistant' and m['phase'] == 'final_answer']
        self.assertEqual(len(final_msgs), 1)
        self.assertIn('已按你确认的 4 项决策一次完整落地', final_msgs[0]['text'])
        # Trailing read_board / post_message / swarm_wait remain commentary
        self.assertEqual([m['phase'] for m in phased[-3:]], ['commentary', 'commentary', 'commentary'])

    def test_orphaned_bg_task_before_final_reply_and_trailing_swarm_wait_does_not_stick(self):
        root_id = '332da222-af3e-426b-8d07-468d4316b4e8'
        child_id = '4f1ee2f3-b0e7-493d-a7c7-c38e0ae59370'
        tpath = self._transcript_path(root_id)
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T07:00:00Z', 'content': '<USER_REQUEST>\neat问题优化\n</USER_REQUEST>'},
            {'step_index': 2882, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T07:44:10Z',
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"find /Users/test -name playwright"'}}]},
            {'step_index': 2888, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-11-23T07:44:18Z',
             'content': f'Tool is running as a background task with task id: {root_id}/task-2888\nTask Description: find'},
            {'step_index': 2987, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:05:44Z',
             'content': '最终报告已交付。'},
            {'step_index': 2988, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-23T08:08:12Z',
             'content': f'<SYSTEM_MESSAGE>\n[Message] sender={child_id} content=[swarm] new board message #81\n</SYSTEM_MESSAGE>'},
            {'step_index': 2998, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:09:30Z',
             'tool_calls': [{'name': 'swarm_wait', 'args': {'mentions_only': 'true', 'since': '82'}}]},
            {'step_index': 2999, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE',
             'created_at': '2026-11-23T08:09:50Z',
             'content': 'Waiting for a message that calls on you by name, or on @all posted after #82.'},
        ])
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'eat问题优化', '', 3000, '2026-11-23 08:09:51+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 07:00:00+00:00', 0),
            (child_id, '', '', 20, '2026-11-23 08:09:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'monitor', root_id, 1, 0, 0, '0001-01-01 00:00:00+00:00', -1),
        ])

        now_30m_later = agy_sessions._parse_timestamp('2026-11-23T08:30:00Z')
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=now_30m_later))
        self.assertFalse(agy_sessions.conversation_has_active_background_work(
            root_id, transcript_path=tpath, gemini_home=self.gemini, now=now_30m_later,
        ))

    def test_running_child_or_transitive_descendant_keeps_root_running(self):
        root_id = '11111111-1111-4111-8111-111111111111'
        child_id = '22222222-2222-4222-8222-222222222222'
        grandchild_id = '33333333-3333-4333-8333-333333333333'
        killed_child_id = '44444444-4444-4444-8444-444444444444'
        tpath = self._transcript_path(root_id)
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T09:00:00Z', 'content': '<USER_REQUEST>\nSwarm task\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T09:01:00Z',
             'tool_calls': [{'name': 'swarm_wait', 'args': {'since': '1'}}]},
        ])

        # Case 1: Direct child RUNNING (even with zero last_modified_time like freshly spawned worker)
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'Active Swarm', '', 10, '2026-11-23 09:01:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 09:00:00+00:00', 0),
            (child_id, '', '', 2, '0001-01-01 00:00:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'coder-1', root_id, 1, 1, 0, '0001-01-01 00:00:00+00:00', -1),
        ])
        sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        by_id = {s['native_session_id']: s for s in sessions}
        self.assertTrue(by_id[root_id]['running'])
        self.assertFalse(by_id[root_id]['idle'])
        self.assertTrue(agy_sessions.conversation_has_active_background_work(
            root_id, transcript_path=tpath, gemini_home=self.gemini,
        ))

        # Case 2: Direct child IDLE, grandchild RUNNING -> still running
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'Active Swarm', '', 10, '2026-11-23 09:01:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 09:00:00+00:00', 0),
            (child_id, '', '', 2, '2026-11-23 09:01:05+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'coder-1', root_id, 1, 1, 0, '0001-01-01 00:00:00+00:00', -1),
            (grandchild_id, '', '', 2, '2026-11-23 09:01:10+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'helper', child_id, 2, 1, 0, '0001-01-01 00:00:00+00:00', -1),
        ])
        sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        by_id = {s['native_session_id']: s for s in sessions}
        self.assertTrue(by_id[root_id]['running'])
        self.assertFalse(by_id[root_id]['idle'])

        # Case 3: Child IDLE + not_fully_idle=1 with unfinished background task in child's own transcript
        child_tpath = self._transcript_path(child_id)
        now_iso = '2026-11-23T09:10:00Z'
        _write_jsonl(child_tpath, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT', 'created_at': now_iso, 'content': 'worker'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': now_iso,
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"pytest"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': now_iso,
             'content': f'Tool is running as a background task with task id: {child_id}/task-7'},
        ])
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'Active Swarm', '', 10, '2026-11-23 09:10:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 09:00:00+00:00', 0),
            (child_id, '', '', 2, '2026-11-23 09:10:01+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'coder-1', root_id, 1, 1, 0, '0001-01-01 00:00:00+00:00', -1),
        ])
        with patch.object(agy_sessions.time, 'time', return_value=agy_sessions._parse_timestamp('2026-11-23T09:11:00Z')):
            sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
            by_id = {s['native_session_id']: s for s in sessions}
            self.assertTrue(by_id[root_id]['running'])
            self.assertFalse(by_id[root_id]['idle'])

        # Case 4: Killed child marked RUNNING is ignored -> root settles idle
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'Active Swarm', '', 10, '2026-11-23 09:01:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 09:00:00+00:00', 0),
            (killed_child_id, '', '', 2, '2026-11-23 09:01:05+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'old-worker', root_id, 1, 1, 1, '0001-01-01 00:00:00+00:00', -1),
        ])
        sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        by_id = {s['native_session_id']: s for s in sessions}
        self.assertFalse(by_id[root_id]['running'])
        self.assertTrue(by_id[root_id]['idle'])

    def test_non_daemon_background_task_vs_daemon_completion_kill_parallel_and_ttl(self):
        root_id = '55555555-5555-4555-8555-555555555555'
        tpath = self._transcript_path(root_id)
        t0_iso = '2026-11-23T09:00:00Z'
        t0 = agy_sessions._parse_timestamp(t0_iso)

        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'Build Task', '', 5, '2026-11-23 09:00:10+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 09:00:00+00:00', 0),
        ])

        # 1. Unfinished non-daemon run_command -> stays running=True, idle=False
        base_rows = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nRun long build\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"make test"', 'WaitMsBeforeAsync': '5000'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Created At: 2026-11-23T01:00:00-08:00\nTool is running as a background task with task id: {root_id}/task-42\nTask Description: make test'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'content': '已在后台启动测试，等待完成。'},
        ]
        _write_jsonl(tpath, base_rows)
        with patch.object(agy_sessions.time, 'time', return_value=t0 + 60):
            self.assertTrue(agy_sessions.has_active_background_task(tpath, now=t0 + 60))
            sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
            by_id = {s['native_session_id']: s for s in sessions}
            self.assertTrue(by_id[root_id]['running'])
            self.assertFalse(by_id[root_id]['idle'])

        # 2. Same unmodified cached file > 2 hours later -> expires to False
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 7201))

        # 3. SYSTEM_MESSAGE with sender=.../task-42 clears active task
        _write_jsonl(tpath, base_rows + [
            {'step_index': 4, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-23T09:02:00Z',
             'content': f'<SYSTEM_MESSAGE>\n[Message] sender={root_id}/task-42 content=Task id "{root_id}/task-42" finished\n</SYSTEM_MESSAGE>'},
        ])
        with patch.object(agy_sessions.time, 'time', return_value=t0 + 180):
            self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 180))
            sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
            by_id = {s['native_session_id']: s for s in sessions}
            self.assertFalse(by_id[root_id]['running'])
            self.assertTrue(by_id[root_id]['idle'])

        # 4. manage_task Action=kill clears active task
        _write_jsonl(tpath, base_rows + [
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-23T09:02:00Z',
             'tool_calls': [{'name': 'manage_task', 'args': {'Action': '"kill"', 'TaskId': f'"{root_id}/task-42"'}}]},
        ])
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 180))

        # 5. IsDaemon=True (both bool True and JSON string 'true') on run_command and schedule does NOT block idle
        for tool_name, daemon_val in (
            ('run_command', True),
            ('run_command', 'true'),
            ('schedule', True),
            ('schedule', 'true'),
        ):
            _write_jsonl(tpath, [
                {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
                 'content': '<USER_REQUEST>\nStart dev server\n</USER_REQUEST>'},
                {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
                 'tool_calls': [{'name': tool_name, 'args': {'CommandLine': '"npm run dev"', 'IsDaemon': daemon_val}}]},
                {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
                 'content': f'Tool is running as a background task with task id: {root_id}/task-99'},
            ])
            self.assertFalse(
                agy_sessions.has_active_background_task(tpath, now=t0 + 30),
                f'Expected daemon {tool_name} IsDaemon={daemon_val!r} not to block idle',
            )
            with patch.object(agy_sessions.time, 'time', return_value=t0 + 30):
                sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
                by_id = {s['native_session_id']: s for s in sessions}
                self.assertFalse(by_id[root_id]['running'])
                self.assertTrue(by_id[root_id]['idle'])

        # 6. Non-daemon one-shot schedule DOES block idle until completed
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nWait 60s then check\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [{'name': 'schedule', 'args': {'DurationSeconds': '60', 'Prompt': '"check"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-100'},
        ])
        self.assertTrue(agy_sessions.has_active_background_task(tpath, now=t0 + 30))

        # 7. Parallel tool calls: daemon task-452 ignored while sibling non-daemon task-453 stays active
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nStart server and build\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [
                 {'name': 'run_command', 'args': {'CommandLine': '"echo hi"'}},
                 {'name': 'run_command', 'args': {'CommandLine': '"node server.mjs"', 'IsDaemon': 'true'}},
                 {'name': 'run_command', 'args': {'CommandLine': '"xcodebuild"'}},
             ]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'created_at': t0_iso,
             'content': 'Command exited with code 0.\nhi'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-452'},
            {'step_index': 4, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-453'},
        ])
        self.assertTrue(agy_sessions.has_active_background_task(tpath, now=t0 + 30))
        # Once non-daemon task-453 completes, only daemon task-452 remains -> False
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nStart server and build\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [
                 {'name': 'run_command', 'args': {'CommandLine': '"echo hi"'}},
                 {'name': 'run_command', 'args': {'CommandLine': '"node server.mjs"', 'IsDaemon': 'true'}},
                 {'name': 'run_command', 'args': {'CommandLine': '"xcodebuild"'}},
             ]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'created_at': t0_iso,
             'content': 'Command exited with code 0.\nhi'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-452'},
            {'step_index': 4, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-453'},
            {'step_index': 5, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-23T09:01:00Z',
             'content': f'<SYSTEM_MESSAGE>\nTask id "{root_id}/task-453" exited 0\n</SYSTEM_MESSAGE>'},
        ])
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 90))

    def test_conversation_has_active_background_work_conservative_when_no_evidence(self):
        unknown_id = '99999999-9999-4999-8999-999999999999'
        self.assertTrue(agy_sessions.conversation_has_active_background_work(
            unknown_id, transcript_path=None, gemini_home=self.gemini,
        ))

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

        # 1. One-shot timer expires after duration + 30s grace even without SYSTEM_MESSAGE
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

        # 2. Timer description alone (when PLANNER_RESPONSE scrolled off) also expires by Timer: 3m
        _write_jsonl(tpath, [
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-2\nTask Description: Timer: 3m, Prompt: check'},
        ])
        self.assertTrue(agy_sessions.has_active_background_task(tpath, now=t0 + 60))
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 211))

        # 3. manage_task(Action='list') reconciles stale tasks while keeping live non-daemon tasks
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': t0_iso,
             'content': '<USER_REQUEST>\nRun two jobs\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': t0_iso,
             'tool_calls': [
                 {'name': 'run_command', 'args': {'CommandLine': '"job1"'}},
                 {'name': 'run_command', 'args': {'CommandLine': '"job2"'}},
             ]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-10'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': t0_iso,
             'content': f'Tool is running as a background task with task id: {root_id}/task-11'},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': '2026-11-27T07:01:00Z',
             'tool_calls': [{'name': 'manage_task', 'args': {'Action': '"list"'}}]},
            {'step_index': 5, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'DONE', 'created_at': '2026-11-27T07:01:01Z',
             'content': (
                 'Created At: 2026-11-26T23:01:01-08:00\n'
                 'You have 2 background task(s) currently running:\n'
                 + json.dumps([
                     {'taskId': f'{root_id}/task-11', 'toolName': 'run_command', 'toolSummary': 'job2'},
                     {'taskId': f'{root_id}/task-99', 'toolName': 'schedule', 'toolSummary': 'cron (daily at 23:30)', 'description': 'Cron: 30 23 * * *'},
                 ])
             )},
        ])
        self.assertTrue(agy_sessions.has_active_background_task(tpath, now=t0 + 90))
        # Now task-11 finishes -> task-10 was already pruned by manage_task(list), so False!
        rows = [json.loads(line) for line in tpath.read_text(encoding='utf-8').splitlines()]
        rows.append({
            'step_index': 6, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'created_at': '2026-11-27T07:02:00Z',
            'content': f'<SYSTEM_MESSAGE>\n[Message] sender={root_id}/task-11 content=Task id "{root_id}/task-11" exited 0\n</SYSTEM_MESSAGE>',
        })
        _write_jsonl(tpath, rows)
        self.assertFalse(agy_sessions.has_active_background_task(tpath, now=t0 + 150))

        # 4. manage_task(Action='list') returning 0 clears all active tasks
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

        # 5. Cross-turn orphan: Turn 1's unfinished task is pruned once Turn 2 completes with a text reply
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
        # Subagent A: sent an interim send_message, THEN launched a background run_command and parked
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
        # Subagent B: launched a background run_command WITHOUT ever calling send_message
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


class AntigravityBackgroundIdleHttpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.gemini = self.root / '.gemini'
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.ws_json = json.dumps([self.workspace.as_uri()])

        allow_roots = agy_dispatch.allowed_brain_roots(self.gemini)
        patches = [
            patch.object(agy_sessions, 'GEMINI_HOME', self.gemini),
            patch.object(agy_dispatch, 'allowed_brain_roots', return_value=allow_roots),
            patch.object(server, 'DATA_DIR', self.data),
            patch.object(server, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(server, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(server, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(server.claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(server.antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(server, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(server, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(server, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(server, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(server, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(server, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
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
        server.set_antigravity_transport_mode('cli', self.data)

        self.board = server.Board(('127.0.0.1', 0), server.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        patcher = patch.object(server, 'PORT', self.port)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

    def _transcript_path(self, cid):
        return self.gemini / 'antigravity' / 'brain' / cid / '.system_generated' / 'logs' / 'transcript_full.jsonl'

    def hook(self, event_name, native_id, **extra):
        payload = {
            'hookEventName': event_name,
            'conversationId': native_id,
            'workspacePaths': [str(self.workspace)],
            'cwd': str(self.workspace),
            'modelName': 'gemini-4-pro',
            'lastUserInput': '<USER_REQUEST>\neat问题优化\n</USER_REQUEST>',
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

    def browser(self, method, path, body=None):
        headers = {'Host': f'127.0.0.1:{self.port}', 'User-Agent': 'Mozilla/5.0 TestBrowser'}
        if method in {'POST', 'PUT'}:
            headers['Origin'] = self.origin
            headers['Content-Type'] = 'application/json'
        raw = json.dumps(body).encode() if body is not None else None
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data.startswith(b'{') else data)
        finally:
            conn.close()

    def test_stop_hook_settles_parked_swarm_wait_and_exposes_final_answer_in_messages_api(self):
        root_id = 'aaaa1111-bbbb-4ccc-8ddd-eeeeeeee0001'
        child_id = 'aaaa1111-bbbb-4ccc-8ddd-eeeeeeee0002'
        tpath = self._transcript_path(root_id)
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T08:00:00Z', 'content': '<USER_REQUEST>\neat问题优化\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:05:44Z', 'content': '全部优化与 TestFlight 发布已完成。'},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:08:13Z',
             'tool_calls': [{'name': 'read_board', 'args': {'since': '80'}}]},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:09:11Z',
             'tool_calls': [{'name': 'post_message', 'args': {'text': '"@monitor [done] all done"'}}]},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:09:30Z',
             'tool_calls': [{'name': 'swarm_wait', 'args': {'mentions_only': 'true', 'since': '82'}}]},
        ])
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'eat问题优化', '', 5, '2026-11-23 08:09:51+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 08:00:00+00:00', 0),
            (child_id, '', '', 2, '2026-11-23 08:09:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'monitor', root_id, 1, 0, 0, '0001-01-01 00:00:00+00:00', -1),
        ])

        sid = self.hook('PreInvocation', root_id, invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.assertEqual(self.board.sessions[sid]['status'], 'running')

        res = self.hook('Stop', root_id, executionNum=1, terminationReason='NO_TOOL_CALL',
                        fullyIdle=False, transcriptPath=str(tpath))
        self.assertEqual(res['output'], {'decision': 'allow'})
        self.assertIsNone(res['wait'])
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')

        status, body = self.browser('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(status, 200)
        final_msgs = [m for m in body['messages'] if m.get('phase') == 'final_answer']
        self.assertEqual(len(final_msgs), 1)
        self.assertEqual(final_msgs[0]['text'], '全部优化与 TestFlight 发布已完成。')

    def test_stop_hook_keeps_running_when_swarm_child_running_or_non_daemon_bg_task_active(self):
        # A) Running Swarm child -> Stop(fullyIdle=False) keeps status='running'
        root_swarm = 'bbbb1111-bbbb-4ccc-8ddd-eeeeeeee0001'
        child_swarm = 'bbbb1111-bbbb-4ccc-8ddd-eeeeeeee0002'
        t_swarm = self._transcript_path(root_swarm)
        _write_jsonl(t_swarm, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T09:00:00Z', 'content': '<USER_REQUEST>\nSwarm work\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T09:00:10Z',
             'tool_calls': [{'name': 'swarm_wait', 'args': {'since': '1'}}]},
        ])
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_swarm, 'Swarm work', '', 2, '2026-11-23 09:00:10+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 09:00:00+00:00', 0),
            (child_swarm, '', '', 2, '0001-01-01 00:00:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'worker-1', root_swarm, 1, 1, 0, '0001-01-01 00:00:00+00:00', -1),
        ])
        sid_swarm = self.hook('PreInvocation', root_swarm, invocationNum=1, transcriptPath=str(t_swarm))['session_id']
        self.hook('Stop', root_swarm, executionNum=1, terminationReason='NO_TOOL_CALL',
                  fullyIdle=False, transcriptPath=str(t_swarm))
        self.assertEqual(self.board.sessions[sid_swarm]['status'], 'running')
        self.assertEqual(self.board.sessions[sid_swarm]['last_event'], 'background_wait')

        # B) Non-daemon background run_command -> keeps running until SYSTEM_MESSAGE arrives
        root_bg = 'cccc1111-bbbb-4ccc-8ddd-eeeeeeee0001'
        t_bg = self._transcript_path(root_bg)
        now_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        bg_rows = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': now_iso,
             'content': '<USER_REQUEST>\nRun tests\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': now_iso,
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"pytest"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': now_iso,
             'content': f'Tool is running as a background task with task id: {root_bg}/task-42'},
        ]
        _write_jsonl(t_bg, bg_rows)
        sid_bg = self.hook('PreInvocation', root_bg, invocationNum=1, transcriptPath=str(t_bg))['session_id']
        self.hook('Stop', root_bg, executionNum=1, terminationReason='NO_TOOL_CALL',
                  fullyIdle=False, transcriptPath=str(t_bg))
        self.assertEqual(self.board.sessions[sid_bg]['status'], 'running')
        self.assertEqual(self.board.sessions[sid_bg]['last_event'], 'background_wait')

        # Once task-42 completes, Stop(fullyIdle=False) (e.g. if a daemon is also running) settles to completed
        _write_jsonl(t_bg, bg_rows + [
            {'step_index': 3, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'created_at': now_iso,
             'content': f'<SYSTEM_MESSAGE>\n[Message] sender={root_bg}/task-42 content=done\n</SYSTEM_MESSAGE>'},
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': now_iso,
             'content': '测试全部通过。'},
        ])
        self.hook('Stop', root_bg, executionNum=2, terminationReason='NO_TOOL_CALL',
                  fullyIdle=False, transcriptPath=str(t_bg))
        self.assertEqual(self.board.sessions[sid_bg]['status'], 'completed')

        # C) Daemon run_command alone settles immediately on Stop(fullyIdle=False)
        root_daemon = 'dddd1111-bbbb-4ccc-8ddd-eeeeeeee0001'
        t_daemon = self._transcript_path(root_daemon)
        _write_jsonl(t_daemon, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': now_iso,
             'content': '<USER_REQUEST>\nLaunch dev server\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': now_iso,
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': '"npm run dev"', 'IsDaemon': 'true'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING', 'created_at': now_iso,
             'content': f'Tool is running as a background task with task id: {root_daemon}/task-1'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'created_at': now_iso,
             'content': '本地开发服务器已启动在 3000 端口。'},
        ])
        sid_daemon = self.hook('PreInvocation', root_daemon, invocationNum=1, transcriptPath=str(t_daemon))['session_id']
        self.hook('Stop', root_daemon, executionNum=1, terminationReason='NO_TOOL_CALL',
                  fullyIdle=False, transcriptPath=str(t_daemon))
        self.assertEqual(self.board.sessions[sid_daemon]['status'], 'completed')

    def test_parked_swarm_wait_stop_dispatches_queued_followup(self):
        root_id = 'eeee1111-bbbb-4ccc-8ddd-eeeeeeee0001'
        child_id = 'eeee1111-bbbb-4ccc-8ddd-eeeeeeee0002'
        tpath = self._transcript_path(root_id)
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-23T08:00:00Z', 'content': '<USER_REQUEST>\nSwarm\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:05:00Z', 'content': '已完成。'},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-23T08:06:00Z',
             'tool_calls': [{'name': 'swarm_wait', 'args': {'since': '10'}}]},
        ])
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'Swarm', '', 3, '2026-11-23 08:06:01+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, '2026-11-23 08:00:00+00:00', 0),
            (child_id, '', '', 2, '2026-11-23 08:05:50+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'worker', root_id, 1, 0, 0, '0001-01-01 00:00:00+00:00', -1),
        ])
        sid = self.hook('PreInvocation', root_id, invocationNum=1, transcriptPath=str(tpath))['session_id']
        started = threading.Event()
        with patch.object(server.cli_turn_runner, 'build_antigravity_command', return_value=['/usr/local/bin/agy']), \
                patch.object(server.cli_turn_runner, 'CliTurnRunner') as runner_cls:
            runner_cls.return_value.start.side_effect = started.set
            status, queued = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '继续优化文档',
                'client_request_id': 'req_parked_dispatch',
            })
            self.assertEqual((status, queued['queued']), (202, True))
            self.hook('Stop', root_id, executionNum=1, terminationReason='NO_TOOL_CALL',
                      fullyIdle=False, transcriptPath=str(tpath))
            self.assertTrue(started.wait(timeout=2.0))

    def test_incremental_read_antigravity_transcript_preserves_multi_day_cron_final_answers(self):
        root_id = 'ffff1111-bbbb-4ccc-8ddd-eeeeeeee0001'
        tpath = self._transcript_path(root_id)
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
        sid = self.hook('PreInvocation', root_id, invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.hook('Stop', root_id, executionNum=1, terminationReason='NO_TOOL_CALL',
                  fullyIdle=False, transcriptPath=str(tpath))
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')

        # Incremental Read 1: Day 1 complete
        status, body1 = self.browser('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(status, 200)
        self.assertEqual([m['phase'] for m in body1['messages']], [None, 'commentary', 'final_answer'])
        self.assertTrue(all('turn_end' not in m for m in body1['messages']))

        # Day 2 cron wakes up and runs tool calls (session is running / open_turn=True)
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
        self.hook('PreInvocation', root_id, invocationNum=2, transcriptPath=str(tpath))
        self.assertEqual(self.board.sessions[sid]['status'], 'running')

        # Incremental Read 2 while Day 2 is running: Day 1 MUST remain final_answer!
        status, body2 = self.browser('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(status, 200)
        self.assertEqual([m['phase'] for m in body2['messages']], [None, 'commentary', 'final_answer', 'commentary'])
        self.assertEqual(body2['messages'][2]['text'], 'Day 1 巡检报告已完成。')
        self.assertTrue(all('turn_end' not in m for m in body2['messages']))

        # Day 2 finishes with its final report
        day2_done_rows = day2_running_rows + [
            {'step_index': 6, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:45:00Z', 'content': 'Day 2 巡检报告已完成。'},
        ]
        _write_jsonl(tpath, day2_done_rows)
        self.hook('Stop', root_id, executionNum=2, terminationReason='NO_TOOL_CALL',
                  fullyIdle=False, transcriptPath=str(tpath))
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')

        # Incremental Read 3: BOTH Day 1 and Day 2 reports are final_answer!
        status, body3 = self.browser('GET', f'/api/sessions/{sid}/messages')
        self.assertEqual(status, 200)
        self.assertEqual(
            [m['phase'] for m in body3['messages']],
            [None, 'commentary', 'final_answer', 'commentary', 'final_answer'],
        )
        self.assertEqual(body3['messages'][2]['text'], 'Day 1 巡检报告已完成。')
        self.assertEqual(body3['messages'][4]['text'], 'Day 2 巡检报告已完成。')
        self.assertTrue(all('turn_end' not in m for m in body3['messages']))


if __name__ == '__main__':
    unittest.main()
