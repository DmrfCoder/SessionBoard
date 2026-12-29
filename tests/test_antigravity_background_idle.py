"""TDD regression tests for Antigravity background idle & scheduled-turn final answers (Tatai)."""
from datetime import datetime, timezone
import json
import os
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

    def _background_command(self, native_id, started, log_path=None):
        at = datetime.fromtimestamp(started, timezone.utc).isoformat()
        content = f'Tool is running as a background task with task id: {native_id}/task-1'
        if log_path is not None:
            content += f'\nTask logs are available at: {log_path.as_uri()}'
        return [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': at, 'content': '检查构建'},
            {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'created_at': at,
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'git status'}}]},
            {'type': 'GENERIC', 'source': 'MODEL', 'status': 'RUNNING', 'created_at': at, 'content': content},
        ]

    def test_cli_canceling_converges_after_grace_in_probe_and_discovery(self):
        native = '4a4b3c2d-1e0f-4a5b-8c9d-e0f123456789'
        path = self._transcript_path(native, app='antigravity-cli')
        started = 1_800_000_000
        at = datetime.fromtimestamp(started, timezone.utc).isoformat()
        _write_jsonl(path, [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': at, 'content': '执行评测'},
            {'type': 'PLANNER_RESPONSE', 'status': 'ERROR', 'created_at': at, 'content': '权限被拒'},
        ])
        os.utime(path, (started, started))
        _create_summaries_db(self.gemini, 'antigravity-cli', [
            (native, '评测', '', 2, at, self.ws_json, 'CASCADE_RUN_STATUS_CANCELING', '', '', 0, 1, 0, at, 0),
        ])
        for age, idle in ((14, False), (15, True)):
            with self.subTest(age=age), patch.object(agy_sessions.time, 'time', return_value=started + age):
                probe = agy_sessions.probe_conversation_status(native, gemini_home=self.gemini)
                self.assertTrue(probe['known'])
                [discovered], _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
                delta = agy_sessions.discover_sessions_delta(gemini_home=self.gemini, active_native_ids=[native])
                self.assertEqual(delta.full, age == 14)
                for item in (probe, discovered, *delta.items):
                    self.assertEqual((item['running'], item['idle']), (False, idle))
                self.assertEqual(len(delta.items), 1)

    def test_cli_summary_idle_requires_safe_tail_and_no_active_work(self):
        native = '4b4b3c2d-1e0f-4a5b-8c9d-e0f123456789'
        child = '4c4b3c2d-1e0f-4a5b-8c9d-e0f123456789'
        path = self._transcript_path(native, app='antigravity-cli')
        started = 1_800_000_000
        at = datetime.fromtimestamp(started, timezone.utc).isoformat()
        user = {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': at, 'content': '执行评测'}
        final = {'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'created_at': at, 'content': '评测结束'}
        fault = {'type': 'GENERIC', 'status': 'ERROR', 'created_at': at, 'content': '权限被拒'}
        stay_canceling = 'CASCADE_RUN_STATUS_CANCELING'
        for status, not_idle, tail, child_active, age, idle in (
            (stay_canceling, 1, user, False, 40, False),
            (stay_canceling, 1, fault, True, 40, False),
            (stay_canceling, 1, self._background_command(native, started)[-1], False, 40, False),
            ('', 0, final, False, 1, True),
            ('', 0, final, True, 40, False),
            ('', 0, fault, False, 15, False),
            ('', 1, final, False, 1, False),
            ('CASCADE_RUN_STATUS_CANCELED', 1, fault, False, 1, True),
            ('CASCADE_RUN_STATUS_ERROR', 1, fault, False, 1, True),
            ('CASCADE_RUN_STATUS_FAILED', 1, fault, False, 1, True),
            ('CASCADE_RUN_STATUS_OTHER', 0, fault, False, 40, False),
        ):
            with self.subTest(status=status, not_idle=not_idle, tail=tail, child_active=child_active, age=age):
                _write_jsonl(path, [user, tail])
                os.utime(path, (started, started))
                rows = [(native, '评测', '', 2, at, self.ws_json, status, '', '', 0, not_idle, 0, at, 0)]
                if child_active:
                    rows.append((child, '子代理', '', 1, at, self.ws_json,
                                 'CASCADE_RUN_STATUS_RUNNING', 'coder', native, 1, 1, 0, at, 0))
                _create_summaries_db(self.gemini, 'antigravity-cli', rows)
                with patch.object(agy_sessions.time, 'time', return_value=started + age):
                    probe = agy_sessions.probe_conversation_status(native, gemini_home=self.gemini)
                self.assertTrue(probe['known'])
                self.assertEqual(probe['idle'], idle)
                if idle:
                    self.assertFalse(probe['running'])

    def test_final_team_protocol_releases_prior_background_tasks(self):
        native = '5a4b3c2d-1e0f-4a5b-8c9d-e0f123456789'
        path = self._transcript_path(native)
        now = 1_800_000_000
        rows = self._background_command(native, now - 30)
        at = datetime.fromtimestamp(now - 20, timezone.utc).isoformat()
        _create_summaries_db(self.gemini, 'antigravity', [
            (native, '编队交接', '', 4, at, self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, at, 0),
        ])
        for source, content in (
            ('MODEL', '<tower-delegate to="coder">继续实现</tower-delegate>'),
            (None, '<TOWER-VERDICT status="PASS">通过</TOWER-VERDICT>'),
        ):
            with self.subTest(content=content):
                final = {'type': 'PLANNER_RESPONSE', 'source': source, 'status': 'DONE',
                         'created_at': at, 'content': content}
                _write_jsonl(path, rows + [final])
                os.utime(path, (now - 20, now - 20))
                self.assertEqual(agy_sessions.active_background_tasks(path, now=now), [])
                self.assertFalse(agy_sessions.has_active_background_task(path, now=now))
                with patch.object(agy_sessions.time, 'time', return_value=now):
                    sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
                self.assertTrue(sessions[0]['idle'])
                self.assertFalse(sessions[0]['running'])

        final = {**final, 'source': 'MODEL'}
        for changes in ({'status': 'ERROR'}, {'source': 'SYSTEM'},
                        {'tool_calls': [{'name': 'read_file'}]}, {'content': '<tower-verdict_extra>'}):
            with self.subTest(changes=changes):
                _write_jsonl(path, rows + [{**final, **changes}])
                self.assertTrue(agy_sessions.has_active_background_task(path, now=now))

        later = {**rows[-1], 'content': rows[-1]['content'].replace('task-1', 'task-2'), 'created_at': at}
        _write_jsonl(path, rows + [final, later])
        self.assertEqual([task['id'] for task in agy_sessions.active_background_tasks(path, now=now)],
                         ['bg:task-2'])

    def test_explicit_log_refreshes_activity_without_transcript_update(self):
        native = '6a4b3c2d-1e0f-4a5b-8c9d-e0f123456789'
        path = self._transcript_path(native)
        now = 1_800_000_000
        explicit_log = self.root / '构建 输出.log'
        explicit_log.write_text('编译进行中', encoding='utf-8')
        _write_jsonl(path, self._background_command(native, now - 8_000, explicit_log))
        os.utime(explicit_log, (now - 601, now - 601))
        task, = agy_sessions.active_background_tasks(path, now=now)
        self.assertTrue(task['stalled_hint'])
        self.assertNotIn('stalled', task)
        self.assertTrue(agy_sessions.has_active_background_task(path, now=now))

        os.utime(explicit_log, (now - 10, now - 10))
        task, = agy_sessions.active_background_tasks(path, now=now)
        self.assertEqual(task['updated_at'], now - 10)
        self.assertFalse(task.get('stalled_hint'))
        self.assertTrue(agy_sessions.has_active_background_task(path, now=now))

    def test_empty_log_warns_but_keeps_fourteen_minute_command_running(self):
        native = '7a4b3c2d-1e0f-4a5b-8c9d-e0f123456789'
        path = self._transcript_path(native)
        started = 1_800_000_000
        at = datetime.fromtimestamp(started + 30, timezone.utc).isoformat()
        rows = self._background_command(native, started)
        _write_jsonl(path, rows + [
            {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
             'created_at': at, 'content': '检查完成'},
        ])
        os.utime(path, (started + 30, started + 30))
        log = path.parent.parent / 'tasks' / 'task-1.log'
        log.parent.mkdir()
        log.touch()
        os.utime(log, (started, started))
        _create_summaries_db(self.gemini, 'antigravity', [
            (native, '检查构建', '', 4, at, self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, at, 0),
        ])
        for age, warning in ((179, False), (180, True), (300, True), (840, True)):
            with self.subTest(age=age), patch.object(agy_sessions.time, 'time', return_value=started + age):
                task, = agy_sessions.active_background_tasks(path)
                self.assertEqual(bool(task.get('stalled_hint')), warning)
                self.assertEqual('疑似卡住' in task['summary'], warning)
                self.assertNotIn('stalled', task)
                self.assertTrue(agy_sessions.has_active_background_task(path))
                sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
                self.assertTrue(sessions[0]['running'])
                self.assertEqual(sessions[0]['active_subagents'][0]['summary'], task['summary'])

    def test_nonempty_log_warns_at_ten_minutes_without_releasing_and_timer_expires(self):
        native = '8a4b3c2d-1e0f-4a5b-8c9d-e0f123456789'
        path = self._transcript_path(native)
        started = 1_800_000_000
        at = datetime.fromtimestamp(started, timezone.utc).isoformat()
        log = self.root / 'command.log'
        log.write_text('已有一条输出', encoding='utf-8')
        os.utime(log, (started + 10, started + 10))
        rows = self._background_command(native, started, log)
        _write_jsonl(path, rows)
        self.assertTrue(agy_sessions.has_active_background_task(path, now=started + 609))
        task, = agy_sessions.active_background_tasks(path, now=started + 610)
        self.assertTrue(task['stalled_hint'])
        self.assertNotIn('stalled', task)
        self.assertTrue(agy_sessions.has_active_background_task(path, now=started + 610))

        _write_jsonl(path, rows[:1] + [
            {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'created_at': at,
             'tool_calls': [{'name': 'schedule', 'args': {}}]},
            {'type': 'GENERIC', 'status': 'RUNNING', 'created_at': at,
             'content': f'Tool is running as a background task with task id: {native}/task-2\n'
                        'Task Description: Timer: 20m, Prompt: check'},
        ])
        timer, = agy_sessions.active_background_tasks(path, now=started + 700)
        self.assertFalse(timer.get('stalled_hint'))
        self.assertFalse(timer.get('stalled'))
        self.assertTrue(agy_sessions.has_active_background_task(path, now=started + 700))
        self.assertFalse(agy_sessions.has_active_background_task(path, now=started + 1230))

    def test_command_heartbeat_refreshes_activity_until_terminal_receipt(self):
        native = '8a4b3c2d-1e0f-4a5b-8c9d-e0f123456780'
        path = self._transcript_path(native)
        started = 1_800_000_000
        tid = f'{native}/task-1'
        rows = self._background_command(native, started)

        def event(age, body, sender=tid):
            return {'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM_SDK', 'status': 'DONE',
                    'created_at': datetime.fromtimestamp(started + age, timezone.utc).isoformat(),
                    'content': f'<SYSTEM_MESSAGE>\n[Message] sender={sender} content={body}\n</SYSTEM_MESSAGE>'}

        rows.extend([
            event(480, 'Background command is still running after 480s'),
            {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
             'created_at': datetime.fromtimestamp(started + 481, timezone.utc).isoformat(),
             'content': '仍在等待后台命令的最终回执'},
            event(460, f'Task id "{tid}" is still running after 460s'),
            event(490, 'Result will be sent when the command finished.'),
            event(500, f'Task id "{tid}" completed', sender=f'{native}/task-10'),
        ])
        _write_jsonl(path, rows)
        task, = agy_sessions.active_background_tasks(path, now=started + 500)
        self.assertEqual(task['updated_at'], started + 480)
        self.assertTrue(agy_sessions.has_active_background_task(path, now=started + 500))
        for terminal in ('finished with result: success', 'exited with code 1', 'failed', 'cancelled'):
            with self.subTest(terminal=terminal):
                _write_jsonl(path, rows + [event(830, f'Task id "{tid}" {terminal}')])
                self.assertFalse(agy_sessions.has_active_background_task(path, now=started + 840))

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

    def test_background_command_completion_preserves_both_final_answers(self):
        native = '5a4b3c2d-1e0f-4a5b-8c9d-e0f123456789'
        sid = session_hosts.register('antigravity', native, str(self.workspace))
        board = self._make_board()
        path = self._transcript_path(native)
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'native_session_id': native, 'status': 'running',
        }
        board.antigravity_transcripts[sid] = str(path)
        conclusion = '排查结论：主流程正常，观察到的延迟来自后台补查。'
        supplement = '后台补查已收尾，与上述结论一致。'
        rows = self._background_command(native, 1_800_000_000) + [{
            'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
            'created_at': '2027-01-15T10:22:00Z', 'content': conclusion,
        }]
        notification = {
            'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM', 'status': 'DONE',
            'created_at': '2027-01-15T10:50:00Z',
            'content': (
                'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
                '<SYSTEM_MESSAGE>\n'
                f'[Message] sender={native}/task-1 priority=MESSAGE_PRIORITY_HIGH '
                f'content=Task id "{native}/task-1" finished with result:\n完成\n'
                '</SYSTEM_MESSAGE>'
            ),
        }
        closeout = {
            'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
            'created_at': '2027-01-15T10:51:00Z', 'content': supplement,
        }

        # Reproduce the live transcript cache already holding the first reply before the append.
        _write_jsonl(path, rows)
        self.assertEqual(agy_transcript.read_antigravity_transcript(board, sid)['messages'][-1]['phase'], 'commentary')
        with path.open('a', encoding='utf-8') as stream:
            for row in (notification, closeout):
                stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        board.sessions[sid]['status'] = 'completed'
        warm = agy_transcript.read_antigravity_transcript(board, sid)['messages']
        cold_raw, _ = agy_sessions.read_messages(path)
        cold = agy_sessions.with_phases(cold_raw)
        for messages in (warm, cold):
            first, second = messages[-2:]
            self.assertEqual([first['text'], second['text']], [conclusion, supplement])
            self.assertEqual([first['phase'], second['phase']], ['final_answer', 'final_answer'])
            self.assertFalse(any(item.get('scheduled_turn') for item in (first, second)))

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

    def test_late_running_summary_only_reopens_when_there_is_new_work(self):
        from tatai.hosts.antigravity import watch as agy_watch

        native = '9f102938-4756-4a1b-8c2d-0123456789ab'
        sid = session_hosts.register('antigravity', native, str(self.workspace))
        path = self._transcript_path(native)
        _write_jsonl(path, [
            {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE', 'content': '本轮已完成'},
        ])
        finished = 1_800_000_000
        summary = {
            'native_session_id': native, 'title': '回合状态', 'transcript_path': path,
            'updated_at': finished + 1, 'activity_at': finished + 1, 'prompt_at': finished - 15,
            'turn_started_at': finished - 15, 'running': True,
        }
        for event, elapsed, extra, followup, reopens in (
            ('browser_followup', 5, {}, {}, False),
            ('host_idle_verified', 5, {}, {}, False),
            ('board_stopped', 5, {}, {}, False),
            ('stopped_by_board', 5, {}, {}, False),
            ('Stop', 30, {}, {}, False),
            ('Stop', 5, {'prompt_at': finished - 0.3}, {}, False),
            ('team_turn_done', 5, {'prompt_at': finished + 1}, {}, True),
            ('Stop', 5, {'turn_started_at': finished + 1}, {}, True),
            ('Stop', 5, {'running': False}, {'status': 'running', 'transport': 'cli'}, True),
            ('Stop', 30, {'activity_at': finished + 3}, {}, True),
        ):
            with self.subTest(event=event, elapsed=elapsed, extra=extra, followup=followup):
                board = self._make_board()
                board.excluded_sessions = set()
                board.followups = {sid: followup}
                board.sessions[sid] = task = {
                    'status': 'completed', 'last_event': event, 'completed_at': finished,
                    'updated_at': finished, 'last_activity_at': finished, 'prompt_at': finished - 15,
                }
                with patch.object(agy_sessions, 'discover_sessions', return_value=([{**summary, **extra}], set())), \
                     patch.object(agy_watch.time, 'time', return_value=finished + elapsed):
                    agy_watch.sync_antigravity_sessions(board)
                self.assertEqual(task['status'], 'running' if reopens else 'completed')
                if reopens:
                    self.assertNotIn('completed_at', task)
                else:
                    self.assertEqual(task['completed_at'], finished)

    def test_stale_not_fully_idle_with_final_answer_converges_and_guards_false_positives(self):
        import time
        from tatai.hosts.antigravity import watch as agy_watch

        root_id = '9f102938-4756-4a1b-8c2d-0123456789ab'
        sub_id = '8e019283-7465-4b2c-9d3e-abcdef012345'
        tpath = self._transcript_path(root_id)
        now = time.time()

        def at(seconds_ago):
            return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - seconds_ago))

        bg_rows = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': at(120), 'content': '<USER_REQUEST>\n分析问题\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': at(115),
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'echo hi'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': at(114),
             'content': (
                 f'Created At: {at(114)}\n'
                 f'Tool is running as a background task with task id: {root_id}/task-2\n'
                 'Task Description: echo hi'
             )},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': at(60),
             'content': '完整最终答复：所有排查均已完成。'},
        ]
        _write_jsonl(tpath, bg_rows)
        # Set transcript mtime to 60s ago so updated_at is cleanly >= 15s old
        old_ts = now - 60.0
        os.utime(tpath, (old_ts, old_ts))
        old_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(old_ts))
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, '排查问题', '', 4, old_iso, self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, old_iso, 0),
        ])

        # While task-2 is still RUNNING (no completion SYSTEM_MESSAGE yet), must NOT prematurely converge
        # and must surface task-2 in active_subagents so the board shows the running background task.
        self.assertTrue(agy_sessions._transcript_tail_is_final_answer(tpath))
        discovered_active, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        entry_active = next(item for item in discovered_active if item['native_session_id'] == root_id)
        self.assertTrue(entry_active['running'])
        self.assertFalse(entry_active['idle'])
        self.assertTrue(any(s.get('id') == 'bg:task-2' for s in (entry_active.get('active_subagents') or [])))

        # Once task-2 finishes (SYSTEM_MESSAGE) and the model emits its final answer, stale not_fully_idle=1
        # with no active subagents/background tasks and silent >= 15s must converge to completed.
        bg_rows_done = bg_rows + [
            {'step_index': 4, 'source': 'SYSTEM_SDK', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': at(70),
             'content': f'[Message] sender={root_id}/task-2 content=Task id "{root_id}/task-2" finished'},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': at(60),
             'content': '完整最终答复：所有排查均已完成。'},
        ]
        _write_jsonl(tpath, bg_rows_done)
        os.utime(tpath, (old_ts, old_ts))
        discovered, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        entry = next(item for item in discovered if item['native_session_id'] == root_id)
        self.assertFalse(entry['running'])
        self.assertTrue(entry['idle'])

        # sync_antigravity_sessions converges background_wait -> completed, and transcript exposes final_answer
        board = self._make_board()
        board.excluded_sessions = set()
        board.followups = {}
        sid = session_hosts.register('antigravity', root_id, str(self.workspace))
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'native_session_id': root_id,
            'status': 'running', 'status_pending': False, 'last_event': 'background_wait',
            'updated_at': old_ts, 'last_activity_at': old_ts,
        }
        changed, _ = agy_watch.sync_antigravity_sessions(board, gemini_home=self.gemini)
        self.assertTrue(changed)
        self.assertEqual(board.sessions[sid]['status'], 'completed')
        self.assertEqual(board.sessions[sid]['last_event'], 'host_idle_verified')
        parsed = agy_transcript.read_antigravity_transcript(board, sid)
        self.assertEqual(parsed['messages'][-1]['phase'], 'final_answer')
        self.assertIn('完整最终答复', parsed['messages'][-1]['text'])

        # Negative case A: active background task & silent < 15s -> must stay running=True, idle=False
        recent_ts = now - 5.0
        _write_jsonl(tpath, bg_rows)
        os.utime(tpath, (recent_ts, recent_ts))
        recent_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(recent_ts))
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, '排查问题', '', 4, recent_iso, self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, old_iso, 0),
        ])
        discovered_recent, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        entry_recent = next(item for item in discovered_recent if item['native_session_id'] == root_id)
        self.assertTrue(entry_recent['running'])
        self.assertFalse(entry_recent['idle'])

        # Negative case B: active subagent present -> must stay running=True, idle=False even if silent >= 15s
        os.utime(tpath, (old_ts, old_ts))
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, '排查问题', '', 4, old_iso, self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, old_iso, 0),
            (sub_id, '子代理', '', 1, old_iso, self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'research', root_id, 1, 0, 0, old_iso, 0),
        ], parent_rows=[(sub_id, root_id)])
        discovered_sub, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        entry_sub = next(item for item in discovered_sub if item['native_session_id'] == root_id)
        self.assertTrue(entry_sub['running'])
        self.assertFalse(entry_sub['idle'])

        # Negative case C: transcript tail has tool_calls -> must stay running=True, idle=False
        tool_tail_rows = bg_rows + [
            {'step_index': 4, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': at(55), 'content': '继续执行工具',
             'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'ls'}}]},
        ]
        _write_jsonl(tpath, tool_tail_rows)
        os.utime(tpath, (old_ts, old_ts))
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, '排查问题', '', 5, old_iso, self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, old_iso, 0),
        ])
        self.assertFalse(agy_sessions._transcript_tail_is_final_answer(tpath))
        discovered_tool, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        entry_tool = next(item for item in discovered_tool if item['native_session_id'] == root_id)
        self.assertTrue(entry_tool['running'])
        self.assertFalse(entry_tool['idle'])

    def test_no_immutable_fallback_on_wal_db_failure_marks_status_unknown_and_keeps_running(self):
        from tatai.hosts.antigravity import watch as agy_watch

        cid = 'aaaaaaaa-1111-4222-8333-bbbbbbbbbbbb'
        tpath = self._transcript_path(cid)
        now = 1_800_000_000
        at = datetime.fromtimestamp(now - 30, timezone.utc).isoformat()
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': at, 'content': '<USER_REQUEST>\n思考任务\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': at, 'content': '阶段答复'},
        ])
        _create_summaries_db(self.gemini, 'antigravity', [
            (cid, 'WAL 测试', '', 2, at, self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0, at, 0),
        ])
        db_path = self.gemini / 'antigravity' / 'conversation_summaries.db'

        # 1) Live WAL update without checkpoint is visible when allow_immutable_fallback=False
        con = sqlite3.connect(db_path)
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('UPDATE conversation_summaries SET status = ? WHERE conversation_id = ?',
                    ('CASCADE_RUN_STATUS_RUNNING', cid))
        con.commit()
        con.close()
        sessions_wal, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        entry_wal = next(s for s in sessions_wal if s['native_session_id'] == cid)
        self.assertTrue(entry_wal['running'])
        self.assertFalse(entry_wal['idle'])
        self.assertTrue(entry_wal['summary_known'])
        self.assertFalse(entry_wal['status_unknown'])

        # 2) On transient ?mode=ro failure, allow_immutable_fallback=False retries 3x and NEVER falls back to immutable=1
        seen_uris = []
        real_connect = agy_sessions.sqlite3.connect

        def failing_ro_connect(database, *args, **kwargs):
            seen_uris.append(database)
            if 'immutable=1' not in str(database):
                raise sqlite3.OperationalError('database is locked')
            return real_connect(database, *args, **kwargs)

        with patch.object(agy_sessions.sqlite3, 'connect', side_effect=failing_ro_connect), \
             patch.object(agy_sessions.time, 'sleep'):
            conn_no_fb = agy_sessions._open_readonly_sqlite(db_path, allow_immutable_fallback=False)
            self.assertIsNone(conn_no_fb)
            self.assertEqual(len(seen_uris), 3)
            self.assertTrue(all('immutable=1' not in u for u in seen_uris))

            seen_uris.clear()
            conn_fb = agy_sessions._open_readonly_sqlite(db_path, allow_immutable_fallback=True)
            self.assertIsNotNone(conn_fb)
            conn_fb.close()
            self.assertTrue(any('immutable=1' in u for u in seen_uris))

        # 3) Failed DB read marks status_unknown=True, idle=False, and watch.py keeps running session alive
        board = self._make_board()
        board.excluded_sessions = set()
        board.followups = {}
        sid = session_hosts.register('antigravity', cid, str(self.workspace))
        board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'native_session_id': cid,
            'status': 'running', 'status_pending': False,
            'updated_at': now - 120, 'last_activity_at': now - 120,
        }
        def failing_summaries_connect(database, *args, **kwargs):
            if 'conversation_summaries.db' in str(database):
                raise sqlite3.OperationalError('database is locked')
            return real_connect(database, *args, **kwargs)

        with patch.object(agy_sessions.sqlite3, 'connect', side_effect=failing_summaries_connect), \
             patch.object(agy_sessions.time, 'sleep'), \
             patch.object(agy_watch.time, 'time', return_value=now):
            summaries, _subs, _children, failed_apps, present_apps = agy_sessions._scan_desktop_summaries_with_health(self.gemini)
            self.assertEqual(summaries, {})
            self.assertIn('antigravity', failed_apps)
            self.assertIn('antigravity', present_apps)

            discovered, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
            entry = next(s for s in discovered if s['native_session_id'] == cid)
            self.assertFalse(entry['summary_known'])
            self.assertTrue(entry['status_unknown'])
            self.assertFalse(entry['running'])
            self.assertFalse(entry['idle'])

            probed = agy_sessions.probe_conversation_status(cid, transcript_path=tpath, gemini_home=self.gemini)
            self.assertFalse(probed['known'])
            self.assertTrue(probed['status_unknown'])
            self.assertFalse(probed['running'])
            self.assertFalse(probed['idle'])

            agy_watch.sync_antigravity_sessions(board, gemini_home=self.gemini)
            self.assertEqual(board.sessions[sid]['status'], 'running')

    def test_inspect_transcript_tail_and_probe_conversation_status(self):
        cid = 'bbbbbbbb-2222-4333-8444-cccccccccccc'
        tpath = self._transcript_path(cid)
        ts1 = '2026-11-27T09:00:00Z'
        ts2 = '2026-11-27T09:00:30Z'
        ts1_epoch = agy_sessions._parse_timestamp(ts1)
        ts2_epoch = agy_sessions._parse_timestamp(ts2)

        # Missing transcript
        missing = agy_sessions.inspect_transcript_tail(tpath)
        self.assertEqual(missing, {
            'exists': False,
            'tail_is_final_answer': False,
            'last_final_answer_at': 0.0,
            'tail_awaiting_reply': False,
            'tail_step_at': 0.0,
            'tail_step_index': -1,
            'tail_is_error': False,
            'tail_is_canceled': False,
        })

        # Tail is SYSTEM_MESSAGE(source='SYSTEM') -> tail_awaiting_reply=True
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'created_at': ts1, 'content': '<SYSTEM_MESSAGE>\n[Message] content=继续\n</SYSTEM_MESSAGE>'},
        ])
        tail_sys = agy_sessions.inspect_transcript_tail(tpath)
        self.assertTrue(tail_sys['exists'])
        self.assertTrue(tail_sys['tail_awaiting_reply'])
        self.assertFalse(tail_sys['tail_is_final_answer'])
        self.assertEqual(tail_sys['last_final_answer_at'], 0.0)
        self.assertEqual(tail_sys['tail_step_at'], ts1_epoch)

        # Healthy summaries DB without row yet -> not idle when tail_awaiting_reply=True
        _create_summaries_db(self.gemini, 'antigravity', [])
        probed_unindexed = agy_sessions.probe_conversation_status(cid, transcript_path=tpath, gemini_home=self.gemini)
        self.assertFalse(probed_unindexed['known'])
        self.assertFalse(probed_unindexed['status_unknown'])
        self.assertFalse(probed_unindexed['idle'])
        self.assertTrue(probed_unindexed['tail_awaiting_reply'])

        # Tool calls keep the inference turn open until a real reply arrives
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'created_at': ts1, 'content': '继续'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': ts2, 'content': '调用工具', 'tool_calls': [{'name': 'read_file', 'args': {}}]},
        ])
        tail_tool = agy_sessions.inspect_transcript_tail(tpath)
        self.assertTrue(tail_tool['tail_awaiting_reply'])
        self.assertFalse(tail_tool['tail_is_final_answer'])
        self.assertEqual(tail_tool['last_final_answer_at'], 0.0)

        # Tail is final PLANNER_RESPONSE -> tail_is_final_answer=True with last_final_answer_at
        _write_jsonl(tpath, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'created_at': ts1, 'content': '继续'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': ts2, 'content': '思考完毕，这是最终结论。'},
        ])
        tail_final = agy_sessions.inspect_transcript_tail(tpath)
        self.assertTrue(tail_final['tail_is_final_answer'])
        self.assertFalse(tail_final['tail_awaiting_reply'])
        self.assertEqual(tail_final['last_final_answer_at'], ts2_epoch)

        _create_summaries_db(self.gemini, 'antigravity', [
            (cid, '思考结论', '', 2, '2026-11-27 09:00:30+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0, '2026-11-27 09:00:00+00:00', 0),
        ])
        probed_done = agy_sessions.probe_conversation_status(cid, transcript_path=tpath, gemini_home=self.gemini)
        self.assertTrue(probed_done['known'])
        self.assertFalse(probed_done['running'])
        self.assertTrue(probed_done['idle'])
        self.assertTrue(probed_done['tail_is_final_answer'])
        self.assertEqual(probed_done['last_final_answer_at'], ts2_epoch)

    def test_tail_truth_table_and_checkpoint_activity(self):
        cid = 'bbbbbbbb-2222-4333-8444-cccccccccccc'
        path = self._transcript_path(cid)
        cases = [
            ({'type': 'GENERIC', 'status': status}, True, False, False, False)
            for status in ('DONE', 'RUNNING', 'ERROR')
        ] + [
            ({'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [{'name': 'run_command'}]},
             True, False, False, False),
            ({'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'tool_calls': [{'name': 'ask_question'}]},
             False, False, False, False),
            ({'type': 'PLANNER_RESPONSE', 'status': 'RUNNING'}, True, False, False, False),
            ({'type': 'PLANNER_RESPONSE', 'status': 'ERROR'}, False, True, False, False),
            ({'type': 'PLANNER_RESPONSE', 'status': 'CANCELED'}, False, False, True, False),
            ({'type': 'ERROR_MESSAGE', 'source': 'SYSTEM', 'content': 'Connection failed'},
             False, True, False, False),
            ({'type': 'ERROR_MESSAGE', 'source': 'SYSTEM',
              'content': 'The stream was interrupted. Please continue.'}, True, False, False, False),
            ({'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': 'Final reply'},
             False, False, False, True),
        ]
        for record, awaiting, error, canceled, final in cases:
            with self.subTest(record=record):
                _write_jsonl(path, [
                    dict(record, step_index=36, created_at='2026-11-27T09:00:00Z'),
                    {'type': 'CHECKPOINT', 'step_index': 37, 'created_at': '2026-11-27T09:00:02Z'},
                ])
                for tail in (agy_sessions.inspect_transcript_tail(path), agy_sessions._inspect_transcript_meta(path)['tail_info']):
                    self.assertEqual(tail['tail_awaiting_reply'], awaiting)
                    self.assertEqual(tail['tail_is_error'], error)
                    self.assertEqual(tail['tail_is_canceled'], canceled)
                    self.assertEqual(tail['tail_is_final_answer'], final)
                    self.assertEqual(tail['tail_step_index'], 37)
                    self.assertEqual(tail['tail_step_at'], agy_sessions._parse_timestamp('2026-11-27T09:00:02Z'))

    def test_adaptive_large_tail_and_compact_fallback(self):
        cid = 'bbbbbbbb-2222-4333-8444-cccccccccccc'
        full = self._transcript_path(cid)
        compact = self._transcript_path(cid, full=False)
        for size in (100_000, 700_000, 5_000_000):
            with self.subTest(size=size):
                generic = {'type': 'GENERIC', 'step_index': 36, 'status': 'DONE', 'content': 'x' * size}
                _write_jsonl(full, [{'type': 'USER_INPUT', 'content': 'continue'}, generic])
                _write_jsonl(compact, [dict(generic, content='compact output')])
                for tail in (agy_sessions.inspect_transcript_tail(full), agy_sessions._inspect_transcript_meta(full)['tail_info']):
                    self.assertTrue(tail['tail_awaiting_reply'])
                    self.assertEqual(tail['tail_step_index'], 36)

    def test_stale_idle_summary_cannot_override_tool_tail(self):
        cid = 'bbbbbbbb-2222-4333-8444-cccccccccccc'
        path = self._transcript_path(cid)
        _create_summaries_db(self.gemini, 'antigravity', [
            (cid, 'Deep reasoning', '', 1, '2026-11-27 09:00:00+00:00', self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0, '2026-11-27 09:00:00+00:00', 0),
        ])
        rows = [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'step_index': 0, 'content': 'Deep reasoning',
             'created_at': '2026-11-27T09:00:00Z'},
            {'type': 'GENERIC', 'status': 'DONE', 'step_index': 36, 'content': 'tool output',
             'created_at': '2026-11-27T09:03:00Z'},
        ]
        for final in (False, True):
            _write_jsonl(path, rows + ([{'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE',
                                       'step_index': 37, 'content': 'Final answer',
                                       'created_at': '2026-11-27T09:04:00Z'}] if final else []))
            probe = agy_sessions.probe_conversation_status(cid, transcript_path=path, gemini_home=self.gemini)
            items, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
            item = next(item for item in items if item['native_session_id'] == cid)
            for status in (probe, item):
                self.assertTrue(status['summary_stale'])
                self.assertEqual(status['idle'], final)
                self.assertFalse(status['running'])
                self.assertEqual(status['tail_step_index'], 37 if final else 36)
        self.assertFalse(agy_sessions._is_summary_stale_for_tail(
            {'updated_at': 100, 'step_count': '1'}, dict(agy_sessions._EMPTY_TAIL_INFO, exists=True, tail_step_at=100)))
        self.assertTrue(agy_sessions._is_summary_stale_for_tail(
            {'updated_at': 100, 'step_count': 1}, dict(agy_sessions._EMPTY_TAIL_INFO, exists=True, tail_step_index=1)))
        self.assertTrue(agy_sessions._is_summary_stale_for_tail(
            {'updated_at': 100}, dict(agy_sessions._EMPTY_TAIL_INFO, exists=True), transcript_mtime=103))
        fresh = agy_sessions._tail_status_fields({'status': 'CASCADE_RUN_STATUS_FAILED'},
                                                 dict(agy_sessions._EMPTY_TAIL_INFO))
        self.assertTrue(fresh['terminal_non_idle'])

    def test_watch_guards_pure_thinking_and_team_sidecar_turns_until_reply_or_600s_3_polls(self):
        from tatai.hosts.antigravity import watch as agy_watch

        t0 = 1_800_000_000.0
        cid = 'cccccccc-3333-4444-8555-dddddddddddd'
        sid = session_hosts.register('antigravity', cid, str(self.workspace))
        tpath = self._transcript_path(cid)

        def setup_board(*, is_team=False, tail_awaiting=True, tail_final=False, last_final_at=0.0):
            board = self._make_board()
            board.excluded_sessions = set()
            board.followups = {
                sid: {
                    'transport': 'app_sidecar',
                    'status': 'running',
                    'submitted_at': t0,
                    'updated_at': t0,
                    'internal_team_step': is_team,
                },
            }
            board.sessions = {
                sid: {
                    'session_id': sid,
                    'provider': 'antigravity',
                    'native_session_id': cid,
                    'status': 'running',
                    'status_pending': False,
                    'is_team_worker': is_team,
                    'updated_at': t0,
                    'last_activity_at': t0,
                },
            }

            def update_followup(target_sid, **kwargs):
                with board.lock:
                    board.followups.setdefault(target_sid, {}).update(kwargs)

            board.update_followup = update_followup
            item = {
                'native_session_id': cid,
                'title': '纯思考测试',
                'cwd': str(self.workspace),
                'transcript_path': str(tpath),
                'updated_at': t0,
                'activity_at': t0,
                'running': False,
                'idle': True,
                'summary_known': True,
                'status_unknown': False,
                'tail_is_final_answer': tail_final,
                'last_final_answer_at': last_final_at,
                'tail_awaiting_reply': tail_awaiting,
            }
            return board, item

        # 1) Pure-thinking turn (tail_awaiting_reply=True): 10s & 20s idle polls MUST NOT settle;
        #    deep reasoning remains running at 60/120/300 seconds; a stall fails explicitly at 600 seconds.
        board, item = setup_board(is_team=False, tail_awaiting=True)
        for poll_at in (t0 + 10, t0 + 20, t0 + 35, t0 + 60, t0 + 120, t0 + 300):
            with patch.object(agy_sessions, 'discover_sessions', return_value=([dict(item)], set())), \
                 patch.object(agy_watch.time, 'time', return_value=poll_at):
                agy_watch.sync_antigravity_sessions(board, gemini_home=self.gemini)
            self.assertEqual(board.sessions[sid]['status'], 'running')
            self.assertEqual(board.followups[sid]['status'], 'running')

        # Streak must NOT be persisted into board.sessions, only in-memory on board._agy_idle_streaks
        self.assertNotIn('_agy_idle_streaks', board.sessions[sid])
        self.assertEqual(board._agy_idle_streaks[sid]['count'], 6)

        # Bumping activity_at resets the consecutive streak back to 1
        item_bumped = {**item, 'activity_at': t0 + 310, 'updated_at': t0 + 310}
        with patch.object(agy_sessions, 'discover_sessions', return_value=([item_bumped], set())), \
             patch.object(agy_watch.time, 'time', return_value=t0 + 320):
            agy_watch.sync_antigravity_sessions(board, gemini_home=self.gemini)
        self.assertEqual(board.sessions[sid]['status'], 'running')
        self.assertEqual(board._agy_idle_streaks[sid]['count'], 1)

        # Progress resets the stall clock; third fresh idle poll at 600s after progress is an error.
        with patch.object(agy_sessions, 'discover_sessions', return_value=([dict(item_bumped)], set())), \
             patch.object(agy_watch.time, 'time', return_value=t0 + 909):
            agy_watch.sync_antigravity_sessions(board, gemini_home=self.gemini)
        self.assertEqual(board.sessions[sid]['status'], 'running')
        with patch.object(agy_sessions, 'discover_sessions', return_value=([dict(item_bumped)], set())), \
             patch.object(agy_watch.time, 'time', return_value=t0 + 910):
            agy_watch.sync_antigravity_sessions(board, gemini_home=self.gemini)
        self.assertEqual(board.sessions[sid]['status'], 'completed')
        self.assertEqual(board.followups[sid]['status'], 'failed')
        self.assertEqual(board.followups[sid]['error_code'], 'antigravity_unreplied_timeout')
        self.assertEqual(board.sessions[sid]['last_event'], 'host_unreplied_timeout')
        self.assertTrue(board.sessions[sid]['app_unread'])
        self.assertNotIn(sid, board._agy_idle_streaks)

        # Stale idle snapshots may not count toward an unreplied timeout.
        board_stale, item_stale = setup_board()
        item_stale['summary_stale'] = True
        for elapsed in (60, 120, 300, 700, 710, 720):
            with patch.object(agy_sessions, 'discover_sessions', return_value=([item_stale], set())), \
                 patch.object(agy_watch.time, 'time', return_value=t0 + elapsed):
                agy_watch.sync_antigravity_sessions(board_stale, gemini_home=self.gemini)
            self.assertEqual(board_stale.followups[sid]['status'], 'running')
        self.assertNotIn(sid, board_stale._agy_idle_streaks)

        # Explicit terminal states bypass the unreplied guard even without IDLE.
        for terminal in ('tail_is_error', 'tail_is_canceled', 'terminal_non_idle'):
            board_terminal, item_terminal = setup_board(tail_awaiting=False)
            item_terminal.update(idle=False, **{terminal: True})
            with patch.object(agy_sessions, 'discover_sessions', return_value=([item_terminal], set())), \
                 patch.object(agy_watch.time, 'time', return_value=t0 + 10):
                agy_watch.sync_antigravity_sessions(board_terminal, gemini_home=self.gemini)
            self.assertEqual(board_terminal.followups[sid]['status'], 'completed')
            self.assertNotEqual(board_terminal.sessions[sid]['last_event'], 'host_unreplied_timeout')

        # Active team runs receive a failed worker receipt, not a successful completion.
        board_active, item_active = setup_board(is_team=True)
        for elapsed in (600, 601, 602):
            with patch.object(agy_sessions, 'discover_sessions', return_value=([item_active], set())), \
                 patch.object(agy_watch.time, 'time', return_value=t0 + elapsed), \
                 patch('tatai.core.team_orchestrator.is_team_run_active', return_value=True):
                agy_watch.sync_antigravity_sessions(board_active, gemini_home=self.gemini)
        self.assertEqual(board_active.sessions[sid]['worker_status'], 'failed')
        self.assertEqual(board_active.sessions[sid]['last_event'], 'host_unreplied_timeout')
        self.assertEqual(board_active.followups[sid]['status'], 'failed')

        # Tail / subagent progress also reset the stall clock in background turns.
        for progress_field in ('tail_step_at', 'subagent_activity_at'):
            board_progress, item_progress = setup_board()
            item_progress[progress_field] = t0 + 500
            for elapsed in (600, 601, 602):
                with patch.object(agy_sessions, 'discover_sessions', return_value=([item_progress], set())), \
                     patch.object(agy_watch.time, 'time', return_value=t0 + elapsed):
                    agy_watch.sync_antigravity_sessions(board_progress, gemini_home=self.gemini)
                self.assertEqual(board_progress.followups[sid]['status'], 'running')

        # 2) Team worker (internal_team_step=True) with stale prior-turn final answer (last_final_at < submitted_at - 2)
        #    MUST NOT settle at +10s/+20s, and settles in 1 poll (>8s) once a post-dispatch reply lands!
        board_team, item_team = setup_board(
            is_team=True, tail_awaiting=False, tail_final=True, last_final_at=t0 - 120.0,
        )
        for poll_at in (t0 + 10, t0 + 20):
            with patch.object(agy_sessions, 'discover_sessions', return_value=([dict(item_team)], set())), \
                 patch.object(agy_watch.time, 'time', return_value=poll_at):
                agy_watch.sync_antigravity_sessions(board_team, gemini_home=self.gemini)
            self.assertEqual(board_team.sessions[sid]['status'], 'running')
            self.assertEqual(board_team.followups[sid]['status'], 'running')

        # Post-dispatch reply lands at t0+15 (with updated_at=t0+15), and at t0+25 (>8s later) settles immediately
        item_replied = {
            **item_team,
            'tail_is_final_answer': True,
            'tail_awaiting_reply': False,
            'last_final_answer_at': t0 + 15.0,
            'updated_at': t0 + 15.0,
            'activity_at': t0 + 15.0,
        }
        with patch.object(agy_sessions, 'discover_sessions', return_value=([item_replied], set())), \
             patch.object(agy_watch.time, 'time', return_value=t0 + 25):
            agy_watch.sync_antigravity_sessions(board_team, gemini_home=self.gemini)
        self.assertEqual(board_team.sessions[sid]['status'], 'completed')
        self.assertEqual(board_team.followups[sid]['status'], 'completed')
        self.assertNotIn(sid, board_team._agy_idle_streaks)

        # 3) Explicit stop bypasses unreplied guard immediately
        board_stop, item_stop = setup_board(is_team=True, tail_awaiting=True)
        agy_watch.antigravity_stops(board_stop)[sid] = t0 + 1
        with patch.object(agy_sessions, 'discover_sessions', return_value=([dict(item_stop)], set())), \
             patch.object(agy_watch.time, 'time', return_value=t0 + 2):
            agy_watch.sync_antigravity_sessions(board_stop, gemini_home=self.gemini)
        self.assertEqual(board_stop.sessions[sid]['status'], 'completed')
        self.assertEqual(board_stop.followups[sid]['status'], 'completed')

        # 4) Non-team sidecar turn mid-tool-call (tail_awaiting=False, tail_final=False):
        #    MUST NOT prematurely settle at +10s/+20s when summaries DB transiently reports IDLE.
        board_tool, item_tool = setup_board(
            is_team=False, tail_awaiting=False, tail_final=False, last_final_at=0.0,
        )
        for poll_at in (t0 + 10, t0 + 20, t0 + 35):
            with patch.object(agy_sessions, 'discover_sessions', return_value=([dict(item_tool)], set())), \
                 patch.object(agy_watch.time, 'time', return_value=poll_at):
                agy_watch.sync_antigravity_sessions(board_tool, gemini_home=self.gemini)
            self.assertEqual(board_tool.sessions[sid]['status'], 'running')
            self.assertEqual(board_tool.followups[sid]['status'], 'running')

        # 5) Active hook turn (non-sidecar, last_event='PreToolUse') with tail_final=False:
        #    MUST NOT prematurely drop to completed at +10s/+20s.
        board_hook, item_hook = setup_board(
            is_team=False, tail_awaiting=False, tail_final=False, last_final_at=0.0,
        )
        board_hook.followups.clear()
        board_hook.sessions[sid]['last_event'] = 'PreToolUse'
        board_hook.sessions[sid]['turn_id'] = 'inv-1'
        for poll_at in (t0 + 10, t0 + 20):
            with patch.object(agy_sessions, 'discover_sessions', return_value=([dict(item_hook)], set())), \
                 patch.object(agy_watch.time, 'time', return_value=poll_at):
                agy_watch.sync_antigravity_sessions(board_hook, gemini_home=self.gemini)
            self.assertEqual(board_hook.sessions[sid]['status'], 'running')

        for elapsed in (600, 601, 602):
            with patch.object(agy_sessions, 'discover_sessions', return_value=([dict(item_hook)], set())), \
                 patch.object(agy_watch.time, 'time', return_value=t0 + elapsed):
                agy_watch.sync_antigravity_sessions(board_hook, gemini_home=self.gemini)
        self.assertEqual(board_hook.sessions[sid]['status'], 'completed')
        self.assertEqual(board_hook.sessions[sid]['last_event'], 'host_unreplied_timeout')

    def test_error_stopped_and_prior_turn_idle_subagent_orphan_does_not_block_root_completion(self):
        root_id = '8bfda651-8fbd-4eaf-b46c-0a1c5f89465e'
        sub_id = '716e4b9e-f330-418a-8490-2fe3d3f4f05d'
        root_path = self._transcript_path(root_id)
        sub_path = self._transcript_path(sub_id)
        t0 = 1_800_000_000
        iso = lambda dt: datetime.fromtimestamp(dt, timezone.utc).isoformat()

        # Subagent launched a background command and died without writing a completion record.
        sub_rows = self._background_command(sub_id, t0)
        _write_jsonl(sub_path, sub_rows)
        os.utime(sub_path, (t0 + 20, t0 + 20))
        sub_log = sub_path.parent.parent / 'tasks' / 'task-1.log'
        sub_log.parent.mkdir(parents=True, exist_ok=True)
        sub_log.write_text('Ran 255 tests in 16s\nOK\n', encoding='utf-8')
        os.utime(sub_log, (t0 + 18, t0 + 18))

        # Case A: Same turn, parent received Antigravity's subagent error-stopped notification.
        _write_jsonl(root_path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'created_at': iso(t0 - 60),
             'content': '<USER_REQUEST>\nRun refactor\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE', 'created_at': iso(t0 + 22),
             'content': (
                 '<SYSTEM_MESSAGE>\n[Message] timestamp=' + iso(t0 + 22) + ' sender=system '
                 f'content=The subagent coder with id "{sub_id}" encountered an error and has either stopped '
                 'or failed to start execution: NOT_FOUND (code 404)\n</SYSTEM_MESSAGE>'
             )},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'created_at': iso(t0 + 40),
             'content': '已收口完成。'},
        ])
        os.utime(root_path, (t0 + 40, t0 + 40))
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'Refactor', '', 3, iso(t0 + 40), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, iso(t0 - 60), 0),
            (sub_id, 'Coder', '', 3, iso(t0 + 22), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'neon_coder', root_id, 1, 1, 0, '0001-01-01 00:00:00+00:00', -1),
        ])
        self.assertFalse(agy_sessions.conversation_has_active_background_work(
            root_id, transcript_path=root_path, gemini_home=self.gemini, now=t0 + 60,
        ))
        with patch.object(agy_sessions.time, 'time', return_value=t0 + 60):
            sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        self.assertFalse(sessions[0]['running'])
        self.assertTrue(sessions[0]['idle'])
        self.assertEqual(sessions[0]['active_subagents'], [])

        # Case B: Later turn (error notification scrolled out of tail) — parent started a new board turn
        # at t0 + 3600 and finished with a final answer at t0 + 3645 while idle subagent stayed untouched since t0 + 22.
        _write_jsonl(root_path, [
            {'step_index': 10, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE', 'created_at': iso(t0 + 3600),
             'content': (
                 '<SYSTEM_MESSAGE>\n[Message] sender=system content=【看板追问】\n'
                 '<session-board-request>req_turn2</session-board-request>\n\n'
                 '根据目前的发现，token消耗、时间消耗主要的原因是啥\n</SYSTEM_MESSAGE>'
             )},
            {'step_index': 11, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'created_at': iso(t0 + 3645),
             'content': '最终分析结论。'},
        ])
        os.utime(root_path, (t0 + 3645, t0 + 3645))
        _create_summaries_db(self.gemini, 'antigravity', [
            (root_id, 'Refactor', '', 12, iso(t0 + 3645), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, iso(t0 - 60), 0),
            (sub_id, 'Coder', '', 3, iso(t0 + 22), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'neon_coder', root_id, 1, 1, 0, '0001-01-01 00:00:00+00:00', -1),
        ])
        self.assertFalse(agy_sessions.conversation_has_active_background_work(
            root_id, transcript_path=root_path, gemini_home=self.gemini, now=t0 + 3660,
        ))
        with patch.object(agy_sessions.time, 'time', return_value=t0 + 3660):
            sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        self.assertFalse(sessions[0]['running'])
        self.assertTrue(sessions[0]['idle'])
        self.assertEqual(sessions[0]['active_subagents'], [])

        # Case C: Safety guard — if the subagent's log IS actively updated during Turn 2, root stays running.
        os.utime(sub_log, (t0 + 3630, t0 + 3630))
        self.assertTrue(agy_sessions.conversation_has_active_background_work(
            root_id, transcript_path=root_path, gemini_home=self.gemini, now=t0 + 3660,
        ))
        with patch.object(agy_sessions.time, 'time', return_value=t0 + 3660):
            sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        self.assertTrue(sessions[0]['running'])
        self.assertFalse(sessions[0]['idle'])
        self.assertEqual(len(sessions[0]['active_subagents']), 1)


if __name__ == '__main__':
    unittest.main()
