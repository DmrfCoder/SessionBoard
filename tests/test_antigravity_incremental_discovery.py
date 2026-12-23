"""Unit & performance tests for O(Δ) Antigravity incremental discovery & lock-free sync."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(1, str(REPO_ROOT / 'scripts'))

import antigravity_sessions  # noqa: E402
import session_hosts  # noqa: E402
from tatai import paths  # noqa: E402
from tatai.hosts.antigravity import watch as agy_watch  # noqa: E402


class _TrackingRLock:
    def __init__(self):
        self._lock = threading.RLock()
        self.depth = 0

    def acquire(self, blocking=True, timeout=-1):
        ok = self._lock.acquire(blocking, timeout)
        if ok:
            self.depth += 1
        return ok

    def release(self):
        self.depth -= 1
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


def _create_summaries_db(gemini_home, app, rows):
    db_path = Path(gemini_home) / app / 'conversation_summaries.db'
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        '''CREATE TABLE IF NOT EXISTS conversation_summaries (
            conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT,
            agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
            not_fully_idle INT, killed INT, last_user_input_time TEXT,
            last_user_input_step_index INT)'''
    )
    conn.execute(
        'CREATE TABLE IF NOT EXISTS conversation_parents '
        '(conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL)'
    )
    conn.executemany(
        'INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        rows,
    )
    conn.commit()
    conn.close()
    return db_path


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records),
        encoding='utf-8',
    )


def _make_board():
    return SimpleNamespace(
        lock=_TrackingRLock(),
        sessions={},
        excluded_sessions=set(),
        followups={},
        antigravity_transcripts={},
        read_markers={},
        events=Mock(),
        event_seq=0,
    )


class AntigravityIncrementalDiscoveryTests(unittest.TestCase):
    def _build_1816_fixture(self, root):
        gemini_home = root / '.gemini'
        brain_dir = gemini_home / 'antigravity' / 'brain'
        ann_dir = gemini_home / 'antigravity' / 'annotations'
        brain_dir.mkdir(parents=True, exist_ok=True)
        ann_dir.mkdir(parents=True, exist_ok=True)
        workspace = root / 'repo'
        workspace.mkdir(exist_ok=True)
        ws_json = json.dumps([workspace.as_uri()])

        cids = []
        db_rows = []
        for i in range(1816):
            cid = f'20000000-0000-4000-8000-{i:012d}'
            cids.append(cid)
            tpath = brain_dir / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
            _write_jsonl(tpath, [
                {
                    'step_index': 0,
                    'source': 'USER_EXPLICIT',
                    'type': 'USER_INPUT',
                    'created_at': '2026-12-01T10:00:00Z',
                    'content': f'<USER_REQUEST>\nTask {i}\n</USER_REQUEST>',
                },
                {
                    'step_index': 1,
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'status': 'DONE',
                    'created_at': '2026-12-01T10:00:05Z',
                    'content': f'Done {i}',
                    'input_tokens': 100,
                    'output_tokens': 20,
                },
            ])
            ann_path = ann_dir / f'{cid}.pbtxt'
            ann_path.write_text(
                'last_user_view_time: { seconds: 1764583205 }\n',
                encoding='utf-8',
            )
            db_rows.append((
                cid, f'Session {i}', '', 2, '2026-12-01 10:00:05+00:00',
                ws_json, 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
                '2026-12-01 10:00:00+00:00', 0,
            ))
        db_path = _create_summaries_db(gemini_home, 'antigravity', db_rows)
        return gemini_home, workspace, cids, db_path

    def test_1816_session_cold_start_and_steady_state_idle_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / 'data'
            data_dir.mkdir()
            gemini_home, _ws, cids, _db = self._build_1816_fixture(root)
            board = _make_board()

            with patch.object(paths, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DB', data_dir / 'session-hosts.sqlite3'), \
                 patch.object(agy_watch, 'persist_observed'), \
                 patch.object(agy_watch, '_notify_events'):
                # Cold start discovers all 1,816 sessions
                cold = antigravity_sessions.discover_sessions_delta(gemini_home=gemini_home)
                self.assertTrue(cold.full)
                self.assertEqual(len(cold.items), 1816)
                self.assertEqual(len(cold.all_native_ids), 1816)

                # First board sync hydrates all 1,816 sessions via hydrate_all=True
                changed1, _ = agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)
                self.assertTrue(changed1)
                self.assertEqual(len(board.sessions), 1816)

                # Steady-state idle tick: 0 SQLite opens, <= 60 stat calls, < 25ms
                sqlite_opens = []
                stat_calls = []
                orig_open_sql = antigravity_sessions._open_readonly_sqlite
                orig_stat = os.stat
                orig_lstat = os.lstat

                def count_sql(p, *a, **k):
                    sqlite_opens.append(str(p))
                    return orig_open_sql(p, *a, **k)

                def count_stat(p, *a, **k):
                    stat_calls.append(str(p))
                    return orig_stat(p, *a, **k)

                def count_lstat(p, *a, **k):
                    stat_calls.append(str(p))
                    return orig_lstat(p, *a, **k)

                # Warm one idle pass before timing to avoid cold module/JIT effects
                agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)

                # 1) Single discover_sessions_delta() tick: 0 SQLite opens, <= 60 stats, < 25ms
                with patch.object(antigravity_sessions, '_open_readonly_sqlite', side_effect=count_sql), \
                     patch('os.stat', side_effect=count_stat), \
                     patch('os.lstat', side_effect=count_lstat):
                    t0 = time.perf_counter()
                    delta_idle = antigravity_sessions.discover_sessions_delta(gemini_home=gemini_home)
                    delta_ms = (time.perf_counter() - t0) * 1000.0

                self.assertFalse(delta_idle.full)
                self.assertEqual(delta_idle.items, [])
                self.assertEqual(sqlite_opens, [])
                self.assertLessEqual(len(stat_calls), 60)
                self.assertLess(delta_ms, 25.0)

                # 2) Full sync_antigravity_sessions() idle tick: 0 SQLite opens, <= 60 stats, < 25ms
                stat_calls.clear()
                sqlite_opens.clear()
                with patch.object(antigravity_sessions, '_open_readonly_sqlite', side_effect=count_sql), \
                     patch('os.stat', side_effect=count_stat), \
                     patch('os.lstat', side_effect=count_lstat):
                    t1 = time.perf_counter()
                    changed_idle, _ = agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)
                    sync_ms = (time.perf_counter() - t1) * 1000.0

                self.assertFalse(changed_idle)
                self.assertEqual(sqlite_opens, [])
                self.assertLessEqual(len(stat_calls), 60)
                self.assertLess(sync_ms, 25.0)

    def test_incremental_detections_db_new_pbtxt_dirty_and_unread_inplace_pbtxt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / 'data'
            data_dir.mkdir()
            gemini_home, workspace, cids, db_path = self._build_1816_fixture(root)
            board = _make_board()

            with patch.object(paths, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DB', data_dir / 'session-hosts.sqlite3'), \
                 patch.object(agy_watch, 'persist_observed'), \
                 patch.object(agy_watch, '_notify_events'):
                agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)
                self.assertEqual(len(board.sessions), 1816)

                # 1) Single DB summary change detected immediately
                target_db_cid = cids[42]
                conn = sqlite3.connect(db_path)
                conn.execute(
                    'UPDATE conversation_summaries SET title = ?, last_modified_time = ? '
                    'WHERE conversation_id = ?',
                    ('Updated DB Title 42', '2026-12-02 12:00:00+00:00', target_db_cid),
                )
                conn.commit()
                conn.close()
                st_db = db_path.stat()
                os.utime(db_path, ns=(st_db.st_atime_ns, st_db.st_mtime_ns + 1_000_000))

                changed, _ = agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)
                self.assertTrue(changed)
                sid_42 = session_hosts.canonical('antigravity', target_db_cid)
                self.assertEqual(board.sessions[sid_42]['title'], 'Updated DB Title 42')

                # 2) Single new .pbtxt + transcript detected immediately
                new_cid = '30000000-0000-4000-8000-000000001817'
                new_tpath = gemini_home / 'antigravity' / 'brain' / new_cid / '.system_generated' / 'logs' / 'transcript.jsonl'
                _write_jsonl(new_tpath, [
                    {
                        'step_index': 0,
                        'source': 'USER_EXPLICIT',
                        'type': 'USER_INPUT',
                        'created_at': '2026-12-03T09:00:00Z',
                        'content': '<USER_REQUEST>\nBrand New Session\n</USER_REQUEST>',
                    },
                ])
                new_ann = gemini_home / 'antigravity' / 'annotations' / f'{new_cid}.pbtxt'
                new_ann.write_text(
                    'title: "New Annotation Title"\nlast_user_view_time: { seconds: 1764752400 }\n',
                    encoding='utf-8',
                )
                changed2, _ = agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)
                self.assertTrue(changed2)
                self.assertEqual(len(board.sessions), 1817)
                new_sid = session_hosts.canonical('antigravity', new_cid)
                self.assertEqual(board.sessions[new_sid]['title'], 'Brand New Session')
                self.assertNotIn(new_sid, board.read_markers)

                # 3) mark_native_dirty(nid) detects transcript update immediately
                dirty_cid = cids[100]
                dirty_tpath = gemini_home / 'antigravity' / 'brain' / dirty_cid / '.system_generated' / 'logs' / 'transcript.jsonl'
                with dirty_tpath.open('a', encoding='utf-8') as f:
                    f.write(json.dumps({
                        'step_index': 2,
                        'source': 'MODEL',
                        'type': 'PLANNER_RESPONSE',
                        'status': 'DONE',
                        'created_at': '2026-12-04T08:00:00Z',
                        'content': 'Follow-up turn',
                        'input_tokens': 500,
                        'output_tokens': 50,
                    }) + '\n')
                st_tr = dirty_tpath.stat()
                os.utime(dirty_tpath, ns=(st_tr.st_atime_ns, st_tr.st_mtime_ns + 1_000_000))
                antigravity_sessions.mark_native_dirty(dirty_cid, gemini_home=gemini_home)

                delta_dirty = antigravity_sessions.discover_sessions_delta(gemini_home=gemini_home)
                self.assertFalse(delta_dirty.full)
                dirty_items = {it['native_session_id']: it for it in delta_dirty.items}
                self.assertIn(dirty_cid, dirty_items)
                self.assertEqual(dirty_items[dirty_cid]['last_turn_tokens'], 670)

                # 4) In-place .pbtxt edit on an unread session (even without dir mtime change)
                unread_cid = cids[200]
                unread_sid = session_hosts.canonical('antigravity', unread_cid)
                board.sessions[unread_sid]['app_unread'] = True
                board.sessions[unread_sid]['last_activity_at'] = 1765000000.0
                board.read_markers[unread_sid] = 1764583205.0

                ann_200 = gemini_home / 'antigravity' / 'annotations' / f'{unread_cid}.pbtxt'
                ann_dir = ann_200.parent
                orig_dir_st = ann_dir.stat()
                ann_200.write_text(
                    'title: "Updated Unread Annotation Title"\nlast_user_view_time: { seconds: 1765000050 }\n',
                    encoding='utf-8',
                )
                st_200 = ann_200.stat()
                os.utime(ann_200, ns=(st_200.st_atime_ns, st_200.st_mtime_ns + 1_000_000))
                # Restore directory mtime so detection relies strictly on unread_native_ids
                os.utime(ann_dir, ns=(orig_dir_st.st_atime_ns, orig_dir_st.st_mtime_ns))

                changed4, _ = agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)
                self.assertTrue(changed4)
                self.assertEqual(board.sessions[unread_sid]['title'], 'Updated Unread Annotation Title')
                self.assertEqual(board.read_markers[unread_sid], 1764583205.0)
                self.assertIs(board.sessions[unread_sid]['app_unread'], True)

    def test_lock_free_pending_desktop_question_and_find_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / 'data'
            data_dir.mkdir()
            gemini_home = root / '.gemini'
            workspace = root / 'repo'
            workspace.mkdir()

            active_cid = '40000000-0000-4000-8000-000000000001'
            tpath = gemini_home / 'antigravity' / 'brain' / active_cid / '.system_generated' / 'logs' / 'transcript.jsonl'
            q_payload = json.dumps([{'question': '是否继续部署？', 'options': ['是', '否']}], ensure_ascii=False)
            _write_jsonl(tpath, [
                {
                    'step_index': 0,
                    'source': 'USER_EXPLICIT',
                    'type': 'USER_INPUT',
                    'created_at': '2026-12-05T10:00:00Z',
                    'content': '<USER_REQUEST>\n部署测试\n</USER_REQUEST>',
                },
                {
                    'step_index': 1,
                    'source': 'MODEL',
                    'type': 'PLANNER_RESPONSE',
                    'status': 'DONE',
                    'created_at': '2026-12-05T10:00:05Z',
                    'content': '请确认',
                    'tool_calls': [{'name': 'ask_question', 'args': {'questions': q_payload}}],
                },
            ])
            _create_summaries_db(gemini_home, 'antigravity', [(
                active_cid, '部署测试', '', 2, '2026-12-05 10:00:05+00:00',
                json.dumps([workspace.as_uri()]), 'CASCADE_RUN_STATUS_RUNNING', '', '', 0, 1, 0,
                '2026-12-05 10:00:00+00:00', 0,
            )])

            board = _make_board()
            phantom_cid = '50000000-0000-4000-8000-000000000099'
            phantom_sid = session_hosts.canonical('antigravity', phantom_cid)
            board.sessions[phantom_sid] = {
                'session_id': phantom_sid,
                'provider': 'antigravity',
                'native_session_id': phantom_cid,
                'launch_id': phantom_cid,
                'status': 'running',
                'created_by_board': True,
            }

            pq_depths = []
            find_depths = []
            orig_pq = antigravity_sessions.pending_desktop_question
            orig_find = antigravity_sessions.find_transcript

            def spy_pq(*args, **kwargs):
                pq_depths.append(board.lock.depth)
                return orig_pq(*args, **kwargs)

            def spy_find(*args, **kwargs):
                find_depths.append(board.lock.depth)
                return orig_find(*args, **kwargs)

            with patch.object(paths, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DB', data_dir / 'session-hosts.sqlite3'), \
                 patch.object(agy_watch, 'persist_observed'), \
                 patch.object(agy_watch, '_notify_events'), \
                 patch.object(antigravity_sessions, 'pending_desktop_question', side_effect=spy_pq), \
                 patch.object(antigravity_sessions, 'find_transcript', side_effect=spy_find):
                changed, _ = agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)

            self.assertTrue(changed)
            self.assertEqual(board.lock.depth, 0)
            self.assertTrue(pq_depths)
            self.assertTrue(all(d == 0 for d in pq_depths), f'pending_desktop_question ran under lock: {pq_depths}')
            self.assertTrue(find_depths)
            self.assertTrue(all(d == 0 for d in find_depths), f'find_transcript ran under lock: {find_depths}')
            active_sid = session_hosts.canonical('antigravity', active_cid)
            self.assertTrue(board.sessions[active_sid].get('desktop_awaiting_question'))
            self.assertNotIn(phantom_sid, board.sessions)

    def test_monkeypatched_discover_sessions_routes_verbatim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / 'data'
            data_dir.mkdir()
            gemini_home = root / '.gemini'
            board = _make_board()
            fake_cid = '60000000-0000-4000-8000-000000000001'
            fake_item = {
                'native_session_id': fake_cid,
                'title': 'Patched Discovery',
                'summary_title': 'Patched Discovery',
                'cwd': str(root),
                'created_at': 1765000000.0,
                'updated_at': 1765000010.0,
                'activity_at': 1765000010.0,
                'running': False,
                'idle': True,
            }

            with patch.object(paths, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DB', data_dir / 'session-hosts.sqlite3'), \
                 patch.object(agy_watch, 'persist_observed'), \
                 patch.object(agy_watch, '_notify_events'), \
                 patch.object(antigravity_sessions, 'discover_sessions', return_value=([fake_item], set())) as patched_discover, \
                 patch.object(antigravity_sessions, 'discover_sessions_delta', side_effect=AssertionError('should not call delta when discover_sessions is patched')):
                changed, _ = agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)

            self.assertTrue(changed)
            patched_discover.assert_called_once_with(gemini_home=gemini_home)
            sid = session_hosts.canonical('antigravity', fake_cid)
            self.assertIn(sid, board.sessions)
            self.assertEqual(board.sessions[sid]['title'], 'Patched Discovery')

    def test_desktop_viewed_session_excluded_from_unread_and_not_restatted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / 'data'
            data_dir.mkdir()
            gemini_home = root / '.gemini'
            brain_dir = gemini_home / 'antigravity' / 'brain'
            ann_dir = gemini_home / 'antigravity' / 'annotations'
            brain_dir.mkdir(parents=True)
            ann_dir.mkdir(parents=True)
            workspace = root / 'repo'
            workspace.mkdir()
            ws_json = json.dumps([workspace.as_uri()])

            cids = []
            db_rows = []
            for i in range(40):
                cid = f'70000000-0000-4000-8000-{i:012d}'
                cids.append(cid)
                tpath = brain_dir / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
                _write_jsonl(tpath, [
                    {
                        'step_index': 0,
                        'source': 'USER_EXPLICIT',
                        'type': 'USER_INPUT',
                        'created_at': '2026-12-01T10:00:00Z',
                        'content': f'<USER_REQUEST>\nViewed Test {i}\n</USER_REQUEST>',
                    },
                    {
                        'step_index': 1,
                        'source': 'MODEL',
                        'type': 'PLANNER_RESPONSE',
                        'status': 'DONE',
                        'created_at': '2026-12-01T10:00:05Z',
                        'content': f'Done {i}',
                    },
                ])
                (ann_dir / f'{cid}.pbtxt').write_text(
                    'last_user_view_time: { seconds: 1764583205 }\n',
                    encoding='utf-8',
                )
                db_rows.append((
                    cid, f'Session {i}', '', 2, '2026-12-01 10:00:05+00:00',
                    ws_json, 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
                    '2026-12-01 10:00:00+00:00', 0,
                ))
            _create_summaries_db(gemini_home, 'antigravity', db_rows)

            board = _make_board()
            viewed_cid = cids[35]
            viewed_sid = session_hosts.canonical('antigravity', viewed_cid)
            alert_cid = cids[36]
            alert_sid = session_hosts.canonical('antigravity', alert_cid)

            # Simulate Board.active_session_ids / Board.unread_session_ids where unread_session_ids
            # includes sessions with app_unread=True regardless of read_markers.
            board.active_session_ids = lambda provider=None: frozenset()
            board.unread_session_ids = lambda provider=None: frozenset({viewed_sid, alert_sid})

            with patch.object(paths, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DB', data_dir / 'session-hosts.sqlite3'), \
                 patch.object(agy_watch, 'persist_observed'), \
                 patch.object(agy_watch, '_notify_events'):
                agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)
                # Mark viewed_sid as app_unread=True, but desktop-viewed (read_markers >= last_activity_at)
                board.sessions[viewed_sid]['app_unread'] = True
                board.sessions[viewed_sid]['last_activity_at'] = 1765000000.0
                board.read_markers[viewed_sid] = 1765000050.0
                # Mark alert_sid with _conflict_alert_unread=True (should still be included)
                board.sessions[alert_sid]['_conflict_alert_unread'] = True
                board.read_markers[alert_sid] = 1765000050.0

                recorded_args = []
                stat_paths = []
                orig_delta = antigravity_sessions.discover_sessions_delta
                orig_stat = os.stat
                orig_lstat = os.lstat

                def spy_delta(*args, **kwargs):
                    recorded_args.append(dict(kwargs))
                    return orig_delta(*args, **kwargs)

                def spy_stat(p, *a, **k):
                    stat_paths.append(str(p))
                    return orig_stat(p, *a, **k)

                def spy_lstat(p, *a, **k):
                    stat_paths.append(str(p))
                    return orig_lstat(p, *a, **k)

                # Tick 1 uses shard [0:16], so index 35 is NOT in the cold shard
                with patch.object(antigravity_sessions, 'discover_sessions_delta', side_effect=spy_delta), \
                     patch('os.stat', side_effect=spy_stat), \
                     patch('os.lstat', side_effect=spy_lstat):
                    agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)

                self.assertEqual(len(recorded_args), 1)
                unread_arg = recorded_args[0]['unread_native_ids']
                self.assertNotIn(viewed_cid, unread_arg)
                self.assertIn(alert_cid, unread_arg)
                viewed_stats = [p for p in stat_paths if viewed_cid in p]
                self.assertEqual(viewed_stats, [], f'Desktop-viewed session was re-statted: {viewed_stats}')

    def test_completed_session_with_active_followup_or_status_pending_included_in_active_native_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / 'data'
            data_dir.mkdir()
            gemini_home = root / '.gemini'
            brain_dir = gemini_home / 'antigravity' / 'brain'
            brain_dir.mkdir(parents=True)
            workspace = root / 'repo'
            workspace.mkdir()
            ws_json = json.dumps([workspace.as_uri()])

            followup_cid = '80000000-0000-4000-8000-000000000001'
            pending_cid = '80000000-0000-4000-8000-000000000002'
            idle_cid = '80000000-0000-4000-8000-000000000003'
            db_rows = []
            for cid in (followup_cid, pending_cid, idle_cid):
                tpath = brain_dir / cid / '.system_generated' / 'logs' / 'transcript.jsonl'
                _write_jsonl(tpath, [{
                    'step_index': 0,
                    'source': 'USER_EXPLICIT',
                    'type': 'USER_INPUT',
                    'created_at': '2026-12-01T10:00:00Z',
                    'content': f'<USER_REQUEST>\nTask {cid}\n</USER_REQUEST>',
                }])
                db_rows.append((
                    cid, f'Session {cid}', '', 1, '2026-12-01 10:00:00+00:00',
                    ws_json, 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
                    '2026-12-01 10:00:00+00:00', 0,
                ))
            _create_summaries_db(gemini_home, 'antigravity', db_rows)

            board = _make_board()
            followup_sid = session_hosts.canonical('antigravity', followup_cid)
            pending_sid = session_hosts.canonical('antigravity', pending_cid)
            codex_sid = 'codex:90000000-0000-4000-8000-000000000099'

            board.active_session_ids = lambda provider=None: frozenset()
            board.unread_session_ids = lambda provider=None: frozenset()
            board.pending_session_ids = lambda provider=None: frozenset({pending_sid})

            with patch.object(paths, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DATA_DIR', data_dir), \
                 patch.object(session_hosts, 'DB', data_dir / 'session-hosts.sqlite3'), \
                 patch.object(agy_watch, 'persist_observed'), \
                 patch.object(agy_watch, '_notify_events'):
                agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)
                # Both sessions are completed on board.sessions, but followup_sid has starting followup
                # and pending_sid is reported by pending_session_ids().
                self.assertEqual(board.sessions[followup_sid]['status'], 'completed')
                self.assertEqual(board.sessions[pending_sid]['status'], 'completed')
                board.sessions[pending_sid]['status_pending'] = True
                board.followups[followup_sid] = {'status': 'starting'}
                board.sessions[codex_sid] = {
                    'session_id': codex_sid,
                    'provider': 'codex',
                    'native_session_id': '90000000-0000-4000-8000-000000000099',
                    'status': 'completed',
                }
                board.followups[codex_sid] = {'status': 'starting'}

                recorded_args = []
                orig_delta = antigravity_sessions.discover_sessions_delta

                def spy_delta(*args, **kwargs):
                    recorded_args.append(dict(kwargs))
                    return orig_delta(*args, **kwargs)

                with patch.object(antigravity_sessions, 'discover_sessions_delta', side_effect=spy_delta):
                    agy_watch.sync_antigravity_sessions(board, gemini_home=gemini_home)

                self.assertEqual(len(recorded_args), 1)
                active_arg = recorded_args[0]['active_native_ids']
                self.assertIn(followup_cid, active_arg)
                self.assertIn(pending_cid, active_arg)
                self.assertNotIn(idle_cid, active_arg)
                self.assertNotIn('90000000-0000-4000-8000-000000000099', active_arg)


if __name__ == '__main__':
    unittest.main()
