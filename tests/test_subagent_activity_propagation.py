"""TDD tests for Option A: Subagent Activity Propagation + Live Active Subagent Progress (SessionBoard)."""
from datetime import datetime, timezone
import http.client
import json
import os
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
import claude_hook_dispatch
import claude_sessions
import confirmation_gate
import server
import session_hosts


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _sql_ts(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d %H:%M:%S+00:00')


def _write_jsonl(path, rows, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')
    if mtime is not None:
        os.utime(path, (mtime, mtime))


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


class AntigravitySubagentDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.gemini = self.root / '.gemini'
        self.workspace = self.root / 'hot-site'
        self.workspace.mkdir()
        self.ws_json = json.dumps([self.workspace.as_uri()])

    def _transcript_path(self, cid, app='antigravity', full=True):
        name = 'transcript_full.jsonl' if full else 'transcript.jsonl'
        return self.gemini / app / 'brain' / cid / '.system_generated' / 'logs' / name

    def test_running_swarm_worker_propagates_activity_and_live_step_summary(self):
        now = time.time()
        parent_ts = now - 540  # 9 minutes ago
        worker_ts = now - 5    # 5 seconds ago
        root_id = '3a251904-cdab-436c-aaa1-95cb4a2b51bf'
        worker_id = '36055185-70ed-4efd-b992-3da3e4b1051d'
        idle_worker_id = '44444444-5555-4666-8777-888888888888'

        _write_jsonl(self._transcript_path(root_id), [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': _iso(parent_ts - 60),
             'content': '<USER_REQUEST>\n热点网站运营专家\n</USER_REQUEST>'},
            {'step_index': 12, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': _iso(parent_ts),
             'tool_calls': [{'name': 'swarm_wait', 'args': {'since': '10'}}]},
        ], mtime=parent_ts)

        _write_jsonl(self._transcript_path(worker_id), [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT',
             'created_at': _iso(parent_ts), 'content': 'Assigned daily-ops work'},
            {'step_index': 8, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': _iso(worker_ts),
             'tool_calls': [{'name': 'run_command', 'args': {'toolSummary': '"登录生产核查服务状态"'}}]},
        ], mtime=worker_ts)

        _write_jsonl(self._transcript_path(idle_worker_id), [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT',
             'created_at': _iso(parent_ts), 'content': 'Assigned verifier work'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': _iso(now - 300),
             'tool_calls': [{'name': 'swarm_wait', 'args': {'since': '12'}}]},
        ], mtime=now - 300)

        rows = [
            (root_id, '热点网站运营专家', '', 13, _sql_ts(parent_ts), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, _sql_ts(parent_ts - 60), 0),
            (worker_id, 'daily ops', '', 9, _sql_ts(worker_ts), self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'daily-ops-20261124', root_id, 1, 1, 0,
             '0001-01-01 00:00:00+00:00', -1),
            (idle_worker_id, 'r18 verifier', '', 4, _sql_ts(now - 300), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'r18-verifier', root_id, 1, 0, 0,
             '0001-01-01 00:00:00+00:00', -1),
        ]
        _create_summaries_db(self.gemini, 'antigravity', rows, [
            (worker_id, root_id),
            (idle_worker_id, root_id),
        ])

        sessions, subagents = agy_sessions.discover_sessions(gemini_home=self.gemini)
        self.assertIn(worker_id, subagents)
        self.assertIn(idle_worker_id, subagents)
        by_id = {s['native_session_id']: s for s in sessions}
        self.assertIn(root_id, by_id)
        item = by_id[root_id]
        self.assertTrue(item['running'])
        self.assertGreaterEqual(item.get('subagent_activity_at', 0), worker_ts - 1.0)
        active = item.get('active_subagents') or []
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]['id'], worker_id[:8])
        self.assertEqual(active[0]['name'], 'daily-ops-20261124')
        self.assertIn('run_command', active[0]['summary'])
        self.assertIn('登录生产核查服务状态', active[0]['summary'])
        self.assertNotIn('`', active[0]['summary'])
        self.assertLessEqual(len(active[0]['summary']), 100)

    def test_standing_monitor_agent_is_excluded_and_does_not_mask_real_stall(self):
        now = time.time()
        parent_ts = now - 660   # 11m ago
        stalled_ts = now - 600  # 10m ago (genuinely hung)
        monitor_ts = now - 5    # 5s ago (cron wakeup)
        root_id = '11111111-2222-4333-8444-555555555555'
        worker_id = '22222222-3333-4444-8555-666666666666'
        monitor_id = '33333333-4444-4555-8666-777777777777'
        monitor2_id = '44444444-5555-4666-8777-888888888889'

        self.assertTrue(agy_sessions._is_monitor_agent('monitor'))
        self.assertTrue(agy_sessions._is_monitor_agent('Monitor'))
        self.assertTrue(agy_sessions._is_monitor_agent('monitor-2'))
        self.assertFalse(agy_sessions._is_monitor_agent('daily-ops-20261124'))

        _write_jsonl(self._transcript_path(root_id), [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': _iso(parent_ts), 'content': '<USER_REQUEST>\n巡检\n</USER_REQUEST>'},
        ], mtime=parent_ts)
        _write_jsonl(self._transcript_path(worker_id), [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT',
             'created_at': _iso(stalled_ts), 'content': 'Worker'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': _iso(stalled_ts),
             'tool_calls': [{'name': 'edit_file', 'args': {'Path': '"/srv/app/official-feeds.mjs"'}}]},
        ], mtime=stalled_ts)
        _write_jsonl(self._transcript_path(monitor_id), [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT',
             'created_at': _iso(monitor_ts), 'content': 'Monitor'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': _iso(monitor_ts),
             'tool_calls': [{'name': 'read_board', 'args': {'status': 'true'}}]},
        ], mtime=monitor_ts)

        rows = [
            (root_id, '巡检', '', 10, _sql_ts(parent_ts), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, _sql_ts(parent_ts), 0),
            (worker_id, 'daily ops', '', 5, _sql_ts(stalled_ts), self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'daily-ops-20261124', root_id, 1, 1, 0,
             '0001-01-01 00:00:00+00:00', -1),
            (monitor_id, 'monitor', '', 20, _sql_ts(monitor_ts), self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'monitor', root_id, 1, 1, 0,
             '0001-01-01 00:00:00+00:00', -1),
            (monitor2_id, 'monitor-1', '', 20, _sql_ts(monitor_ts), self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'monitor-1', root_id, 1, 1, 0,
             '0001-01-01 00:00:00+00:00', -1),
        ]
        _create_summaries_db(self.gemini, 'antigravity', rows, [
            (worker_id, root_id),
            (monitor_id, root_id),
            (monitor2_id, root_id),
        ])

        sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        item = {s['native_session_id']: s for s in sessions}[root_id]
        self.assertTrue(item['running'])
        # Monitor's T-5s wakeup MUST NOT advance subagent_activity_at past stalled worker's T-600s!
        self.assertLess(item.get('subagent_activity_at', 0), now - 500)
        active = item.get('active_subagents') or []
        names = [a['name'] for a in active]
        self.assertEqual(names, ['daily-ops-20261124'])
        self.assertNotIn('monitor', names)
        self.assertNotIn('monitor-1', names)
        self.assertIn('official-feeds.mjs', active[0]['summary'])

    def test_handoff_preserves_monotonic_subagent_activity_and_nested_descendant(self):
        now = time.time()
        parent_ts = now - 540
        worker_a_done_ts = now - 25
        grandchild_ts = now - 4
        root_id = 'aaaa1111-bbbb-4ccc-8ddd-eeee11111111'
        worker_a = 'aaaa2222-bbbb-4ccc-8ddd-eeee22222222'
        grandchild = 'aaaa3333-bbbb-4ccc-8ddd-eeee33333333'

        _write_jsonl(self._transcript_path(root_id), [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': _iso(parent_ts), 'content': '<USER_REQUEST>\n任务\n</USER_REQUEST>'},
        ], mtime=parent_ts)
        _write_jsonl(self._transcript_path(grandchild), [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT',
             'created_at': _iso(grandchild_ts), 'content': 'Helper'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': _iso(grandchild_ts), 'content': '正在比对测试日志\n第二行'},
        ], mtime=grandchild_ts)

        rows = [
            (root_id, '任务', '', 5, _sql_ts(parent_ts), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, _sql_ts(parent_ts), 0),
            (worker_a, 'coder', '', 10, _sql_ts(worker_a_done_ts), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'coder-1', root_id, 1, 0, 0,
             '0001-01-01 00:00:00+00:00', -1),
            (grandchild, 'helper', '', 2, _sql_ts(grandchild_ts), self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'verifier-helper', worker_a, 2, 1, 0,
             '0001-01-01 00:00:00+00:00', -1),
        ]
        _create_summaries_db(self.gemini, 'antigravity', rows, [
            (worker_a, root_id),
            (grandchild, worker_a),
        ])

        sessions, _ = agy_sessions.discover_sessions(gemini_home=self.gemini)
        item = {s['native_session_id']: s for s in sessions}[root_id]
        self.assertTrue(item['running'])
        self.assertGreaterEqual(item['subagent_activity_at'], grandchild_ts - 1.0)
        self.assertEqual([s['name'] for s in item['active_subagents']], ['verifier-helper'])
        self.assertEqual(item['active_subagents'][0]['summary'], '正在比对测试日志')

        # subagent_parent_info walks grandchild -> worker_a -> root_id
        resolved_root, agent_name = agy_sessions.subagent_parent_info(grandchild, gemini_home=self.gemini)
        self.assertEqual(resolved_root, root_id)
        self.assertEqual(agent_name, 'verifier-helper')


class SubagentHookAndSyncHttpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.gemini = self.root / '.gemini'
        self.claude_projects = self.root / '.claude' / 'projects'
        (self.claude_projects / '-work-proj').mkdir(parents=True)
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.ws_json = json.dumps([self.workspace.as_uri()])

        patches = [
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
            patch.object(agy_sessions, 'GEMINI_HOME', self.gemini),
            patch.object(agy_dispatch, 'allowed_brain_roots', lambda gh=None: [(self.gemini / d / 'brain').resolve() for d in agy_dispatch.APP_DIRS]),
            patch.object(claude_hook_dispatch, 'PROJECTS_DIR', self.claude_projects),
            patch.object(claude_sessions, 'PROJECTS_DIR', self.claude_projects),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        server.set_antigravity_transport_mode('app', self.data)

        self.board = server.Board(('127.0.0.1', 0), server.Handler)
        self.port = self.board.server_address[1]
        patcher = patch.object(server, 'PORT', self.port)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

    def _post_hook(self, path, payload):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', path, json.dumps(payload).encode(),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 200, body)
            return body
        finally:
            conn.close()

    def test_sync_antigravity_sessions_updates_running_notifies_sse_and_preserves_completed(self):
        now = time.time()
        parent_ts = now - 540
        worker_ts = now - 4
        root_id = '3a251904-cdab-436c-aaa1-95cb4a2b51bf'
        worker_id = '36055185-70ed-4efd-b992-3da3e4b1051d'
        done_root_id = '99999999-1111-4222-8333-444444444444'
        done_child_id = '99999999-2222-4222-8333-555555555555'

        root_t = self.gemini / 'antigravity' / 'brain' / root_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        worker_t = self.gemini / 'antigravity' / 'brain' / worker_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        done_root_t = self.gemini / 'antigravity' / 'brain' / done_root_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        _write_jsonl(root_t, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': _iso(parent_ts), 'content': '<USER_REQUEST>\n热点网站运营专家\n</USER_REQUEST>'},
        ], mtime=parent_ts)
        _write_jsonl(worker_t, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT',
             'created_at': _iso(worker_ts), 'content': 'worker'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': _iso(worker_ts),
             'tool_calls': [{'name': 'run_command', 'args': {'toolSummary': '"检查生产容器"'}}]},
        ], mtime=worker_ts)
        _write_jsonl(done_root_t, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': _iso(now - 3600), 'content': '<USER_REQUEST>\n旧会话\n</USER_REQUEST>'},
        ], mtime=now - 3600)

        rows = [
            (root_id, '热点网站运营专家', '', 10, _sql_ts(parent_ts), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, _sql_ts(parent_ts), 0),
            (worker_id, 'ops', '', 3, _sql_ts(worker_ts), self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'daily-ops-20261124', root_id, 1, 1, 0,
             '0001-01-01 00:00:00+00:00', -1),
            (done_root_id, '旧会话', '', 5, _sql_ts(now - 3600), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0, _sql_ts(now - 3600), 0),
            (done_child_id, 'old-sub', '', 2, _sql_ts(now - 100), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', 'old-worker', done_root_id, 1, 0, 0,
             '0001-01-01 00:00:00+00:00', -1),
        ]
        _create_summaries_db(self.gemini, 'antigravity', rows, [
            (worker_id, root_id),
            (done_child_id, done_root_id),
        ])

        seq_before = self.board.event_seq
        changed = server.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
        self.assertTrue(changed)
        self.assertGreater(self.board.event_seq, seq_before, 'sync_antigravity_sessions must notify SSE when changed')

        root_sid = session_hosts.canonical('antigravity', root_id)
        done_sid = session_hosts.canonical('antigravity', done_root_id)
        running_row = self.board.sessions[root_sid]
        self.assertEqual(running_row['status'], 'running')
        self.assertGreaterEqual(running_row.get('subagent_activity_at', 0), worker_ts - 1.0)
        self.assertGreaterEqual(running_row.get('last_activity_at', 0), worker_ts - 1.0)
        self.assertEqual(len(running_row.get('active_subagents') or []), 1)
        self.assertEqual(running_row['active_subagents'][0]['name'], 'daily-ops-20261124')

        # Completed session MUST NOT have updated_at / last_activity_at bumped by subagent
        done_row = self.board.sessions[done_sid]
        self.assertEqual(done_row['status'], 'completed')
        self.assertLess(done_row['last_activity_at'], now - 3500)
        self.assertFalse(done_row.get('active_subagents'))

        # Transitioning running -> completed clears active_subagents
        rows[1] = (worker_id, 'ops', '', 4, _sql_ts(worker_ts), self.ws_json,
                   'CASCADE_RUN_STATUS_IDLE', 'daily-ops-20261124', root_id, 1, 0, 0,
                   '0001-01-01 00:00:00+00:00', -1)
        _create_summaries_db(self.gemini, 'antigravity', rows, [(worker_id, root_id), (done_child_id, done_root_id)])
        with self.board.lock:
            self.board.sessions[root_sid]['updated_at'] = now - 20
        seq_before2 = self.board.event_seq
        server.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
        self.assertGreater(self.board.event_seq, seq_before2)
        self.assertEqual(self.board.sessions[root_sid]['status'], 'completed')
        self.assertNotIn('active_subagents', self.board.sessions[root_sid])

    def test_handle_antigravity_hook_realtime_subagent_lifecycle_and_monitor_exclusion(self):
        now = time.time()
        root_id = '77777777-1111-4222-8333-444444444444'
        worker_id = '88888888-1111-4222-8333-555555555555'
        monitor_id = '88888888-2222-4222-8333-666666666666'
        root_sid = session_hosts.register('antigravity', root_id, str(self.workspace))
        worker_sid = session_hosts.canonical('antigravity', worker_id)

        old_ts = now - 540
        with self.board.lock:
            self.board.sessions[root_sid] = {
                'session_id': root_sid, 'provider': 'antigravity', 'native_session_id': root_id,
                'title': '热点网站运营专家', 'cwd': str(self.workspace), 'project_name': 'proj',
                'created_at': old_ts, 'updated_at': old_ts, 'last_activity_at': old_ts,
                'status': 'running', 'observed_by_board': True,
            }

        worker_t = self.gemini / 'antigravity' / 'brain' / worker_id / '.system_generated' / 'logs' / 'transcript.jsonl'
        monitor_t = self.gemini / 'antigravity' / 'brain' / monitor_id / '.system_generated' / 'logs' / 'transcript.jsonl'
        _write_jsonl(worker_t, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT', 'content': 'Worker brief'},
        ])
        _write_jsonl(monitor_t, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT', 'content': 'Monitor brief'},
        ])
        rows = [
            (root_id, '热点网站运营专家', '', 10, _sql_ts(old_ts), self.ws_json,
             'CASCADE_RUN_STATUS_IDLE', '', '', 0, 1, 0, _sql_ts(old_ts), 0),
            (worker_id, 'ops', '', 2, _sql_ts(now), self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'daily-ops-20261124', root_id, 1, 1, 0,
             '0001-01-01 00:00:00+00:00', -1),
            (monitor_id, 'mon', '', 2, _sql_ts(now), self.ws_json,
             'CASCADE_RUN_STATUS_RUNNING', 'monitor', root_id, 1, 1, 0,
             '0001-01-01 00:00:00+00:00', -1),
        ]
        _create_summaries_db(self.gemini, 'antigravity', rows, [
            (worker_id, root_id),
            (monitor_id, root_id),
        ])

        # 1. Monitor PreToolUse must be ignored (no activity bump, not added to active_subagents)
        seq0 = self.board.event_seq
        self._post_hook('/internal/antigravity-hooks', {
            'hookEventName': 'PreToolUse',
            'conversationId': monitor_id,
            'transcriptPath': str(monitor_t),
            'toolCall': {'name': 'read_board', 'args': {'status': True}},
        })
        self.assertNotIn(session_hosts.canonical('antigravity', monitor_id), self.board.sessions)
        self.assertEqual(self.board.sessions[root_sid]['last_activity_at'], old_ts)
        self.assertFalse(self.board.sessions[root_sid].get('active_subagents'))
        self.assertEqual(self.board.event_seq, seq0)

        # 2. Real worker PreToolUse updates parent subagent_activity_at, active_subagents, and SSE
        self._post_hook('/internal/antigravity-hooks', {
            'hookEventName': 'PreToolUse',
            'conversationId': worker_id,
            'transcriptPath': str(worker_t),
            'toolCall': {'name': 'run_command', 'args': {'toolSummary': '登录生产核查服务状态'}},
        })
        self.assertNotIn(worker_sid, self.board.sessions)
        self.assertIn(worker_sid, self.board.excluded_sessions)
        self.assertGreater(self.board.event_seq, seq0)
        parent = self.board.sessions[root_sid]
        self.assertGreater(parent.get('subagent_activity_at', 0), old_ts)
        self.assertGreater(parent.get('last_activity_at', 0), old_ts)
        subs = parent.get('active_subagents') or []
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]['id'], worker_id[:8])
        self.assertEqual(subs[0]['name'], 'daily-ops-20261124')
        self.assertIn('登录生产核查服务状态', subs[0]['summary'])

        # 3. Worker calling swarm_wait removes it from active_subagents
        seq1 = self.board.event_seq
        self._post_hook('/internal/antigravity-hooks', {
            'hookEventName': 'PreToolUse',
            'conversationId': worker_id,
            'transcriptPath': str(worker_t),
            'toolCall': {'name': 'swarm_wait', 'args': {'since': 10}},
        })
        self.assertGreater(self.board.event_seq, seq1)
        self.assertFalse(self.board.sessions[root_sid].get('active_subagents'))

        # 4. Worker resumes, then Stop(fullyIdle=True) removes it from active_subagents
        self._post_hook('/internal/antigravity-hooks', {
            'hookEventName': 'PreToolUse',
            'conversationId': worker_id,
            'transcriptPath': str(worker_t),
            'toolCall': {'name': 'edit_file', 'args': {'Path': '/srv/app/official-feeds.mjs'}},
        })
        self.assertEqual(len(self.board.sessions[root_sid].get('active_subagents') or []), 1)
        self._post_hook('/internal/antigravity-hooks', {
            'hookEventName': 'Stop',
            'conversationId': worker_id,
            'transcriptPath': str(worker_t),
            'fullyIdle': True,
        })
        self.assertFalse(self.board.sessions[root_sid].get('active_subagents'))

    def test_claude_subagent_hooks_update_clear_and_reconcile_subagent_transcripts(self):
        native = '1a2b3c4d-0000-4000-8000-0000000000bb'
        transcript = self.claude_projects / '-work-proj' / f'{native}.jsonl'
        transcript.write_text('{}\n', encoding='utf-8')
        sid = session_hosts.register('claude', native, str(self.workspace))
        old_ts = time.time() - 400

        # Normalize extracts agent_type
        norm = claude_hook_dispatch.normalize({
            'hook_event_name': 'PreToolUse',
            'session_id': native,
            'cwd': str(self.workspace),
            'agent_id': 'agent-abc12345',
            'agent_type': 'Explore',
            'tool_name': 'Grep',
            'tool_input': {'pattern': 'active_subagents'},
        })
        self.assertTrue(norm['subagent'])
        self.assertEqual(norm['agent_type'], 'Explore')

        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'claude', 'native_session_id': native,
                'title': 'Claude 调查', 'cwd': str(self.workspace), 'project_name': 'proj',
                'created_at': old_ts, 'updated_at': old_ts, 'last_activity_at': old_ts,
                'status': 'running', 'observed_by_board': True,
            }
            self.board.claude_transcripts[sid] = str(transcript)

        seq0 = self.board.event_seq
        self._post_hook('/internal/claude-hooks', {
            'hook_event_name': 'PreToolUse',
            'session_id': native,
            'cwd': str(self.workspace),
            'transcript_path': str(transcript),
            'agent_id': 'agent-abc12345',
            'agent_type': 'Explore',
            'tool_name': 'Grep',
            'tool_input': {'pattern': 'active_subagents'},
        })
        self.assertGreater(self.board.event_seq, seq0)
        row = self.board.sessions[sid]
        self.assertGreater(row.get('subagent_activity_at', 0), old_ts)
        self.assertGreater(row.get('last_activity_at', 0), old_ts)
        subs = row.get('active_subagents') or []
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]['id'], 'agent-ab')
        self.assertEqual(subs[0]['name'], 'Explore')
        self.assertIn('Grep', subs[0]['summary'])
        self.assertIn('active_subagents', subs[0]['summary'])

        # SubagentStop removes that subagent
        seq1 = self.board.event_seq
        self._post_hook('/internal/claude-hooks', {
            'hook_event_name': 'SubagentStop',
            'session_id': native,
            'cwd': str(self.workspace),
            'transcript_path': str(transcript),
            'agent_id': 'agent-abc12345',
        })
        self.assertGreater(self.board.event_seq, seq1)
        self.assertFalse(self.board.sessions[sid].get('active_subagents'))

        # Re-add subagent then parent Stop clears both active_subagents and _claude_active_subagents
        self._post_hook('/internal/claude-hooks', {
            'hook_event_name': 'PreToolUse',
            'session_id': native,
            'cwd': str(self.workspace),
            'transcript_path': str(transcript),
            'agent_id': 'agent-def67890',
            'tool_name': 'Bash',
            'tool_input': {'description': 'Run integration suite'},
        })
        self.assertEqual(len(self.board.sessions[sid].get('active_subagents') or []), 1)
        self._post_hook('/internal/claude-hooks', {
            'hook_event_name': 'Stop',
            'session_id': native,
            'cwd': str(self.workspace),
            'transcript_path': str(transcript),
        })
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')
        self.assertNotIn('active_subagents', self.board.sessions[sid])
        self.assertNotIn(sid, getattr(self.board, '_claude_active_subagents', {}))

        # Reconcile observed status checks <stem>/subagents/*.jsonl mtime
        stale_ts = time.time() - 120
        os.utime(transcript, (stale_ts, stale_ts))
        sub_file = transcript.parent / transcript.stem / 'subagents' / 'agent-sub1.jsonl'
        sub_file.parent.mkdir(parents=True, exist_ok=True)
        sub_file.write_text('{}\n', encoding='utf-8')
        with self.board.lock:
            self.board.sessions[sid].update(
                status='running', status_pending=True,
                updated_at=stale_ts, last_activity_at=stale_ts,
            )
        server.reconcile_observed_status(self.board)
        self.assertEqual(self.board.sessions[sid]['status'], 'running',
                         'fresh Claude subagent transcript mtime must keep session running during reconcile')


if __name__ == '__main__':
    unittest.main()
