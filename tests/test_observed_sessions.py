"""Observed display metadata survives restart without inventing host completion."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import server
from tatai.web import handler as web_handler
from tatai.web import routes as web_routes
import session_hosts
from tatai.core import board as core_board
from tatai.core.worktree_guard import WORKTREE_DEPLOY_CONSTRAINT
from tatai.hosts.codex import watch as codex_watch
from tatai import paths
import observed_sessions as observations
import import_observed_sessions as importer
from app_native_bridge import NativeBusy, NativeUnavailable

SID='01a1bf0d-720f-7763-b544-b8daa71b4042'
OTHER='01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
SUGGESTION='This is an app-generated request for a suggested next user message. The user did not write this message.'


def item(sid=SID,status='completed',updated=10):
    return {'session_id':sid,'status':status,'title':'Observed conversation','created_at':1,
            'updated_at':updated,'last_activity_at':updated,'turn_id':'original-turn','provider':'codex'}


class ObservedSessionsTest(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.data=Path(temporary.name)
        self.path=self.data/'observed-sessions.json'
        self.boards=[]
        self.addCleanup(lambda:[board.server_close() for board in self.boards])
        for name,value in [('DATA_DIR',self.data),('CREATED_THREADS_FILE',self.data/'created.json'),
                           ('READ_MARKERS_FILE',self.data/'read.json'),('FOLLOWUP_REQUESTS_FILE',self.data/'requests.json'),
                           ('GLOBAL_STATE',self.data/'app-state.json'),('SESSIONS_DIR',self.data/'rollouts')]:
            q=patch.object(paths,name,value);q.start();self.addCleanup(q.stop)
        for q in [patch.object(core_board,'observation_boundary',return_value=1),
                  patch.object(session_hosts,'observed_sessions',return_value=[])]:
            q.start();self.addCleanup(q.stop)

    def board(self):
        board=core_board.Board(('127.0.0.1',0),web_handler.Handler);self.boards.append(board)
        return board

    def test_hook_only_observation_survives_restart_and_remains_visible_without_rollout(self):
        first=self.board()
        handler=web_handler.Handler.__new__(web_handler.Handler);handler.server=first
        handler.record_plugin_activity({'hook_event_name':'UserPromptSubmit','session_id':SID,
            'turn_id':'original-turn','prompt':'Observed conversation','cwd':'/own/project'})
        self.assertTrue((self.data/'board-state.sqlite3').is_file())
        self.assertIn(SID,observations.read(self.path))
        first.record_rollout_event(SID,'task_complete',first.sessions[SID]['updated_at']+1,'original-turn')
        first.sessions[SID]['model']='model';first.save_observed_sessions()
        second=self.board()
        self.assertEqual(second.sessions[SID]['status'],'completed')
        self.assertEqual(second.sessions[SID]['title'],'Observed conversation')
        self.assertEqual(second.sessions[SID]['model'],'model')
        self.assertEqual(second.followups,{})
        handler.server=second;handler.path='/api/sessions';handler.headers={'Host':paths.HOST}
        handler.send_json=Mock()
        with patch.object(web_routes,'relay_connected',return_value=False),patch.object(session_hosts,'status',return_value={}):
            handler.do_GET()
        self.assertEqual([row['session_id'] for row in handler.send_json.call_args.args[1]['sessions']],[SID])

    def test_worktree_title_and_followup_edit_payload_are_clean_after_restore(self):
        raw = WORKTREE_DEPLOY_CONSTRAINT + '\n\n调整订阅筛选'
        observations.upsert(self.path, [dict(item(), title=raw[:120])])
        board = self.board()
        self.assertEqual(board.sessions[SID]['title'], '未命名任务')

        handler = web_handler.Handler.__new__(web_handler.Handler)
        handler.server = board
        handler.record_plugin_activity({'hook_event_name': 'UserPromptSubmit', 'session_id': OTHER,
                                        'turn_id': 'new-turn', 'prompt': raw})
        self.assertEqual(board.sessions[OTHER]['title'], '调整订阅筛选')

        board.followups[SID] = {'status': 'completed', 'confirmation_pending': True, 'original_prompt': raw}
        with patch.object(session_hosts, 'owner', return_value={'provider': 'codex'}):
            followup, _, known = handler._session_followup_payload(SID, messages=[])
        self.assertTrue(known)
        self.assertEqual(followup['original_prompt'], '调整订阅筛选')
        self.assertEqual(board.followups[SID]['original_prompt'], raw)

    def test_running_restore_waits_for_real_host_read_and_never_assumes_completion(self):
        observations.upsert(self.path,[item(status='running')])
        with patch.object(codex_watch,'native_session_idle') as check:
            board=self.board()
            check.assert_not_called()
        self.assertEqual(board.sessions[SID]['status'],'running')
        self.assertTrue(board.sessions[SID]['status_pending'])
        for failure in [NativeUnavailable('offline'),NativeBusy('busy')]:
            with patch.object(codex_watch,'native_session_idle',side_effect=failure):codex_watch.reconcile_observed_status(board)
            self.assertEqual(board.sessions[SID]['status'],'running')
        with patch.object(codex_watch,'native_session_idle',return_value=True) as check:
            codex_watch.reconcile_observed_status(board)
        check.assert_called_once_with(SID)
        self.assertEqual(board.sessions[SID]['status'],'completed')
        self.assertFalse(board.sessions[SID]['status_pending'])
        self.assertEqual(board.sessions[SID]['last_activity_at'],10)

    def test_newer_host_turn_cannot_be_completed_by_a_stale_status_read(self):
        observations.upsert(self.path,[item(status='running')])
        board=self.board()
        def host_read(_sid):
            board.record_rollout_event(SID,'task_started',20,'new-turn')
            return True
        with patch.object(codex_watch,'native_session_idle',side_effect=host_read):codex_watch.reconcile_observed_status(board)
        self.assertEqual(board.sessions[SID]['status'],'running')
        self.assertEqual(board.sessions[SID]['turn_id'],'new-turn')
        self.assertFalse(board.sessions[SID]['status_pending'])

    def test_only_display_metadata_is_persisted_and_subagents_are_removed(self):
        board=self.board()
        row=item();row.update(prompt='private prompt',messages=['private transcript'],
            delivery={'private':'business result'},bridge=object(),workflow_state='private state')
        board.sessions[SID]=row;board.save_observed_sessions()
        db_file=self.data/'board-state.sqlite3';wal_file=self.data/'board-state.sqlite3-wal'
        raw=db_file.read_bytes()+(wal_file.read_bytes() if wal_file.is_file() else b'')
        for forbidden in ['private prompt','private transcript','business result','private state','bridge','workflow_state']:
            self.assertNotIn(forbidden.encode('utf-8'),raw)
        board.sessions.pop(SID);board.excluded_sessions.add(SID);board.save_observed_sessions()
        self.assertNotIn(SID,observations.read(self.path))

    def test_metadata_refresh_does_not_prune_persisted_hook_only_sessions(self):
        observations.upsert(self.path,[item()]);board=self.board()
        with patch.object(codex_watch,'query_app_server',return_value=[{}]),patch.object(time,'sleep',side_effect=StopIteration):
            with self.assertRaises(StopIteration):codex_watch.refresh_display_metadata(board)
        self.assertIn(SID,board.sessions)
        self.assertIn(SID,observations.read(self.path))

    def test_restored_suggestion_is_removed_but_same_title_with_rollout_stays(self):
        observations.upsert(self.path,[dict(item(SID),title=SUGGESTION,last_event='Interrupt'),
                                       dict(item(OTHER),title=SUGGESTION,last_event='Interrupt')])
        paths.SESSIONS_DIR.mkdir()
        (paths.SESSIONS_DIR/f'rollout-{OTHER}.jsonl').write_text('{}\n')

        board=self.board()
        board.save_observed_sessions()

        self.assertEqual(set(board.sessions),{OTHER})
        self.assertEqual(set(observations.read(self.path)),{OTHER})

    def test_suggestion_hook_does_not_create_a_task(self):
        board=self.board()
        handler=web_handler.Handler.__new__(web_handler.Handler);handler.server=board
        event={'hook_event_name':'UserPromptSubmit','turn_id':'original-turn','cwd':'/own/project'}
        handler.record_plugin_activity(dict(event,session_id=SID,prompt=SUGGESTION+'\n\nSuggest the next message.'))
        handler.record_plugin_activity(dict(event,session_id=OTHER,prompt='Explain this message:\n'+SUGGESTION))
        handler.record_plugin_activity(dict(event,session_id=SID,hook_event_name='Interrupt'))

        self.assertEqual(set(board.sessions),{OTHER})
        self.assertEqual(set(observations.read(self.path)),{OTHER})

    def test_live_persistence_preserves_a_concurrent_import_it_has_not_loaded(self):
        board=self.board();board.sessions[OTHER]=item(OTHER)
        observations.upsert(self.path,[item()])
        board.save_observed_sessions()
        self.assertEqual(set(observations.read(self.path)),{SID,OTHER})

    def test_metadata_and_read_strip_synthetic_model_placeholders(self):
        for bad in ('<synthetic>', '<unknown>', 'synthetic', 'null', '   '):
            row = dict(item(SID), provider='claude', model=bad, effort='max')
            cleaned = observations.metadata(row)
            self.assertNotIn('model', cleaned, bad)
            self.assertEqual(cleaned['effort'], 'max')

        valid = observations.metadata(dict(item(SID), provider='claude', model='claude-fable-5-2'))
        self.assertEqual(valid['model'], 'claude-fable-5-2')

        poisoned = {
            'version': 1,
            'sessions': {
                SID: dict(item(SID), provider='claude', model='<synthetic>', effort='max'),
                OTHER: dict(item(OTHER), provider='claude', model='claude-opus-5-5', effort='high'),
            },
        }
        self.path.write_text(json.dumps(poisoned), encoding='utf-8')
        loaded = observations.read(self.path, restoring=True)
        self.assertNotIn('model', loaded[SID])
        self.assertEqual(loaded[SID]['effort'], 'max')
        self.assertEqual(loaded[OTHER]['model'], 'claude-opus-5-5')

    def test_ephemeral_codex_hooks_ignored_and_stale_ephemeral_rows_pruned(self):
        board = self.board()
        handler = web_handler.Handler.__new__(web_handler.Handler)
        handler.server = board

        # 1. Ephemeral hook (`transcript_path: None`) never creates a session
        handler.record_plugin_activity({
            'hook_event_name': 'UserPromptSubmit',
            'session_id': SID,
            'turn_id': 'ephem-turn',
            'prompt': 'Schema extractor job',
            'cwd': '/tmp',
            'transcript_path': None,
        })
        self.assertNotIn(SID, board.sessions)

        # 2. Pre-existing zombie row with `thread not loaded` and no rollout file is auto-pruned from DB
        observations.upsert(self.path, [item(SID, status='running'), item(OTHER, status='completed')])
        paths.SESSIONS_DIR.mkdir(exist_ok=True)
        (paths.SESSIONS_DIR / f'rollout-{OTHER}.jsonl').write_text('{}\n', encoding='utf-8')

        board2 = self.board()
        self.assertIn(SID, board2.sessions)
        self.assertIn(OTHER, board2.sessions)
        with patch.object(
            codex_watch,
            'query_app_server',
            return_value=[
                {'error': f'thread not loaded: {SID}'},
                {'error': f'thread not loaded: {OTHER}'},
            ],
        ), patch.object(time, 'sleep', side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                codex_watch.refresh_display_metadata(board2)

        self.assertNotIn(SID, board2.sessions)
        self.assertIn(OTHER, board2.sessions)
        self.assertEqual(set(observations.read(self.path)), {OTHER})


class ImportObservedSessionsTest(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name)
        self.snapshot=self.root/'supplied-board-snapshot.json'
        self.data=self.root/'independent-board'
        self.snapshot.write_text(json.dumps({'sessions':[item(),item(OTHER,'running')]}))

    def test_plan_does_not_write_and_apply_is_idempotent(self):
        plan=importer.import_snapshot(self.snapshot,self.data)
        self.assertEqual(plan['sessions'],2);self.assertFalse(self.data.exists())
        applied=importer.import_snapshot(self.snapshot,self.data,apply=True)
        self.assertEqual(applied['added'],2)
        path=self.data/'observed-sessions.json'
        db_file=self.data/'board-state.sqlite3';wal_file=self.data/'board-state.sqlite3-wal'
        before=(db_file.stat().st_mtime_ns,wal_file.stat().st_mtime_ns if wal_file.exists() else None)
        again=importer.import_snapshot(self.snapshot,self.data,apply=True)
        self.assertEqual(again['added'],0);self.assertEqual(again['updated'],0)
        after=(db_file.stat().st_mtime_ns,wal_file.stat().st_mtime_ns if wal_file.exists() else None)
        self.assertEqual(after,before)
        self.assertTrue(observations.read(path)[OTHER]['status_pending'])

    def test_old_import_never_replaces_newer_observation_or_imports_business_fields(self):
        observations.upsert(self.data/'observed-sessions.json',[dict(item(updated=100),title='Newer title')])
        row=item();row.update(messages=['body must not transfer'],workflow={'business':'must not transfer'})
        self.snapshot.write_text(json.dumps({'sessions':[row,item(OTHER)]}))
        importer.import_snapshot(self.snapshot,self.data,apply=True)
        saved=observations.read(self.data/'observed-sessions.json')
        self.assertEqual(saved[SID]['title'],'Newer title')
        self.assertIn(OTHER,saved)
        db_file=self.data/'board-state.sqlite3';wal_file=self.data/'board-state.sqlite3-wal'
        raw=db_file.read_bytes()+(wal_file.read_bytes() if wal_file.is_file() else b'')
        self.assertNotIn(b'must not transfer',raw)

    def test_bad_identity_or_duplicate_snapshot_is_rejected_before_write(self):
        for rows in [[item(),item()],[dict(item(),session_id='not-a-session')]]:
            self.snapshot.write_text(json.dumps({'sessions':rows}))
            with self.assertRaises(ValueError):importer.import_snapshot(self.snapshot,self.data,apply=True)
            self.assertFalse(self.data.exists())

    def test_formal_cli_uses_only_own_data_directory_and_prints_no_transcript(self):
        row=item();row['messages']=['body must not be printed']
        self.snapshot.write_text(json.dumps({'sessions':[row]}))
        with patch.object(importer,'DEFAULT_DATA',self.data),patch('sys.stdout',new_callable=io.StringIO) as out:
            code=importer.main([str(self.snapshot),'--data-dir',str(self.data),'--apply'])
        self.assertEqual(code,0)
        self.assertNotIn('body must not be printed',out.getvalue())
        self.assertEqual(json.loads(out.getvalue())['added'],1)
        other=self.root/'other-project-data'
        with patch.object(importer,'DEFAULT_DATA',self.data),patch('sys.stderr',new_callable=io.StringIO):
            self.assertEqual(importer.main([str(self.snapshot),'--data-dir',str(other),'--apply']),1)
        self.assertFalse(other.exists())


class CrossClientAndHostReadSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_mark_read_bumps_event_seq_and_board_signature_tracks_read_state(self):
        from tatai import paths
        from tatai.core import board as core_board
        from tatai.core.events import board_signature
        from tatai.web import handler as web_handler
        import confirmation_gate

        sid = '77777777-7777-4777-8777-777777777777'
        with patch.object(paths, 'DATA_DIR', self.data), \
                patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'), \
                patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'), \
                patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'), \
                patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'), \
                patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'), \
                patch.object(confirmation_gate, 'DATA_DIR', self.data), \
                patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'), \
                patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'), \
                patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'):
            board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.addCleanup(board.server_close)
            board.sessions[sid] = {
                'session_id': sid, 'provider': 'codex', 'status': 'completed',
                'app_unread': True, 'last_activity_at': 500.0, 'updated_at': 500.0,
            }
            seq_before = board.event_seq
            sig_before = board_signature(board)
            self.assertTrue(board.mark_read(sid))
            self.assertGreater(board.event_seq, seq_before)
            sig_after_read = board_signature(board)
            self.assertNotEqual(sig_before, sig_after_read)

            seq_before_arch = board.event_seq
            self.assertTrue(board.set_archived(sid, True))
            self.assertGreater(board.event_seq, seq_before_arch)
            self.assertNotEqual(sig_after_read, board_signature(board))

    def test_read_claims_the_reply_so_later_non_reply_activity_stays_read(self):
        from tatai.core import board as core_board
        from tatai.web import handler as web_handler
        import confirmation_gate

        with patch.object(paths, 'DATA_DIR', self.data), \
                patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'), \
                patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'), \
                patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'), \
                patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'), \
                patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'), \
                patch.object(confirmation_gate, 'DATA_DIR', self.data), \
                patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'), \
                patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'), \
                patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'):
            board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.addCleanup(board.server_close)

            def unread(sid):
                task = board.sessions[sid]
                return bool(task.get('status') == 'completed' and task.get('app_unread')
                            and task.get('last_activity_at', 0) > board.read_markers.get(sid, 0))

            claude_sid = '88888888-8888-4888-8888-888888888888'
            codex_sid = '99999999-9999-4999-8999-999999999999'
            for sid, provider in ((claude_sid, 'claude'), (codex_sid, 'codex')):
                board.sessions[sid] = {
                    'session_id': sid, 'provider': provider, 'status': 'completed',
                    'app_unread': True, 'last_activity_at': 500.0, 'updated_at': 500.0,
                }
            self.assertTrue(unread(claude_sid))
            self.assertTrue(board.mark_read(claude_sid))
            self.assertFalse(board.sessions[claude_sid]['app_unread'])
            # Activity that is not a reply (e.g. the CLI process exiting) must not resurrect unread.
            board.sessions[claude_sid]['last_activity_at'] = 900.0
            self.assertFalse(unread(claude_sid))
            # The next real turn end flags it again.
            board.sessions[claude_sid].update(app_unread=True, last_activity_at=1000.0)
            self.assertTrue(unread(claude_sid))
            self.assertTrue(board.mark_read(codex_sid))
            self.assertFalse(board.sessions[codex_sid]['app_unread'])

    def test_codex_app_unread_sync_imports_all_identities_and_only_manual_read_clears(self):
        from tatai import paths
        from tatai.core import board as core_board
        from tatai.hosts.codex.app import app_unread_ids
        from tatai.hosts.codex.watch import sync_codex_app_unread
        from tatai.web import handler as web_handler
        import confirmation_gate

        sid_a = '88888888-8888-4888-8888-888888888888'
        sid_b = '99999999-9999-4999-8999-999999999999'
        global_state = self.root / '.codex-global-state.json'
        state_obj = {
            'electron-thread-read-state-v1': {
                'legacyMigration': {'identityKey': 'stale-legacy-id'},
                'unreadByIdentity': {
                    'acct-empty': {'local:host1': []},
                    'acct-active': {'local:host1': [sid_a, sid_b], 'remote-control:x': ['ignore-remote']},
                },
            }
        }
        self.assertEqual(app_unread_ids(state_obj), {sid_a, sid_b})
        global_state.write_text(json.dumps(state_obj), encoding='utf-8')

        with patch.object(paths, 'DATA_DIR', self.data), \
                patch.object(paths, 'GLOBAL_STATE', global_state), \
                patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'), \
                patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'), \
                patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'), \
                patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'), \
                patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'), \
                patch.object(confirmation_gate, 'DATA_DIR', self.data), \
                patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'), \
                patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'), \
                patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'):
            board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.addCleanup(board.server_close)
            board.sessions[sid_a] = {
                'session_id': sid_a, 'provider': 'codex', 'status': 'completed',
                'app_unread': False, 'observed_by_board': True, 'last_event': 'browser_followup',
                'last_activity_at': 1200.0, 'updated_at': 1200.0,
            }
            board.sessions[sid_b] = {
                'session_id': sid_b, 'provider': 'codex', 'status': 'completed',
                'app_unread': False, 'observed_by_board': True,
                'last_activity_at': 1300.0, 'updated_at': 1300.0,
            }
            sync_codex_app_unread(board)
            self.assertTrue(board.sessions[sid_a]['app_unread'])
            self.assertTrue(board.sessions[sid_b]['app_unread'])

            # User clicks sid_a and sid_b in Codex Desktop App -> removed from unreadByIdentity
            state_obj['electron-thread-read-state-v1']['unreadByIdentity']['acct-active']['local:host1'] = []
            global_state.write_text(json.dumps(state_obj) + ' ', encoding='utf-8')
            seq_before = board.event_seq
            self.assertFalse(sync_codex_app_unread(board))
            self.assertEqual(board.event_seq, seq_before)
            for sid in (sid_a, sid_b):
                self.assertTrue(board.sessions[sid]['app_unread'])
                self.assertNotIn(sid, board.read_markers)

            # Reload persisted observations with the desktop unread list still empty.
            board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.addCleanup(board.server_close)
            self.assertFalse(sync_codex_app_unread(board))
            for sid in (sid_a, sid_b):
                self.assertTrue(board.sessions[sid]['app_unread'])
                self.assertTrue(board.mark_read(sid))
                self.assertFalse(board.sessions[sid]['app_unread'])
            self.assertEqual(board.read_markers.get(sid_a), 1200.0)
            self.assertEqual(board.read_markers.get(sid_b), 1300.0)

            with core_board.Board(('127.0.0.1', 0), web_handler.Handler) as restarted:
                desktop_ids = state_obj['electron-thread-read-state-v1']['unreadByIdentity']['acct-active']
                desktop_ids['local:host1'] = [sid_a, sid_b]
                self.assertFalse(sync_codex_app_unread(restarted, state_obj))
                self.assertEqual(restarted.read_markers[sid_a], 1200.0)
                self.assertEqual(restarted.read_markers[sid_b], 1300.0)
                self.assertFalse(restarted.sessions[sid_a]['app_unread'])
                self.assertFalse(restarted.sessions[sid_b]['app_unread'])
                restarted.sessions[sid_a].update(last_activity_at=1400.0, updated_at=1400.0)
                self.assertTrue(sync_codex_app_unread(restarted, state_obj))
                self.assertTrue(restarted.sessions[sid_a]['app_unread'])
                self.assertFalse(restarted.sessions[sid_b]['app_unread'])

    def test_antigravity_desktop_view_leaves_unread_until_manual_read(self):
        import sqlite3
        import antigravity_sessions
        from tatai import paths
        from tatai.core import board as core_board
        from tatai.hosts.antigravity import watch as agy_watch
        from tatai.web import handler as web_handler
        import confirmation_gate
        import session_hosts

        gemini = self.root / 'gemini'
        app_dir = gemini / 'antigravity'
        (app_dir / 'annotations').mkdir(parents=True)
        native_id = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        con = sqlite3.connect(app_dir / 'conversation_summaries.db')
        con.execute('''CREATE TABLE conversation_summaries (
            conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT,
            agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
            not_fully_idle INT, killed INT, last_user_input_time TEXT,
            last_user_input_step_index INT)''')
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            native_id, 'AGY 已读同步测试', '', 2, '2026-11-24 08:00:00+00:00',
            '[]', 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
            '2026-11-24 07:59:00+00:00', 0,
        ))
        con.commit()
        con.close()

        with patch.object(paths, 'DATA_DIR', self.data), \
                patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'), \
                patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'), \
                patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'), \
                patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'), \
                patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'), \
                patch.object(session_hosts, 'DATA_DIR', self.data), \
                patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'), \
                patch.object(confirmation_gate, 'DATA_DIR', self.data), \
                patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'), \
                patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'), \
                patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'):
            board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.addCleanup(board.server_close)
            agy_watch.sync_antigravity_sessions(board, gemini_home=gemini)
            sid = session_hosts.canonical('antigravity', native_id)
            self.assertFalse(board.sessions[sid]['app_unread'])
            turn_done_ts = board.sessions[sid]['last_activity_at'] + 10.0
            board.sessions[sid]['last_activity_at'] = turn_done_ts
            board.sessions[sid]['app_unread'] = True
            self.assertGreater(turn_done_ts, board.read_markers.get(sid, 0))

            # User opens conversation in Antigravity Desktop App -> pbtxt records last_user_view_time > turn_done_ts
            view_secs = int(turn_done_ts) + 5
            ann_file = app_dir / 'annotations' / f'{native_id}.pbtxt'
            ann_file.write_text(
                f'title:"AGY 已读同步测试"  last_user_view_time:{{seconds:{view_secs}  nanos:250000000}}',
                encoding='utf-8',
            )
            next_scan = time.monotonic() + antigravity_sessions._ANN_FULL_SCAN_MIN_INTERVAL
            with patch.object(antigravity_sessions.time, 'monotonic', return_value=next_scan):
                agy_watch.sync_antigravity_sessions(board, gemini_home=gemini)
            self.assertNotIn(sid, board.read_markers)
            self.assertTrue(board.sessions[sid]['app_unread'])

            seq_before = board.event_seq
            self.assertTrue(board.mark_read(sid))
            self.assertGreater(board.event_seq, seq_before)
            self.assertEqual(board.read_markers[sid], turn_done_ts)
            self.assertFalse(board.sessions[sid]['app_unread'])

            restarted = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.addCleanup(restarted.server_close)
            self.assertEqual(restarted.read_markers[sid], turn_done_ts)
            self.assertFalse(restarted.sessions[sid]['app_unread'])
            agy_watch.sync_antigravity_sessions(restarted, gemini_home=gemini)
            self.assertFalse(restarted.sessions[sid]['app_unread'])
            self.assertEqual(restarted.read_markers[sid], turn_done_ts)

            restarted.sessions[sid]['status'] = 'running'
            with sqlite3.connect(app_dir / 'conversation_summaries.db') as db:
                db.execute('UPDATE conversation_summaries SET last_modified_time = ? WHERE conversation_id = ?',
                           ('2026-11-24 08:01:00+00:00', native_id))
            next_scan += antigravity_sessions._ANN_FULL_SCAN_MIN_INTERVAL + 1
            with patch.object(antigravity_sessions.time, 'monotonic', return_value=next_scan):
                agy_watch.sync_antigravity_sessions(restarted, gemini_home=gemini)
            self.assertEqual(restarted.sessions[sid]['status'], 'completed')
            self.assertTrue(restarted.sessions[sid]['app_unread'])
            self.assertGreater(restarted.sessions[sid]['last_activity_at'], restarted.read_markers[sid])


class BackgroundExtractorFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_classifier_matches_headless_extractors_without_matching_human_discussions(self):
        self.assertTrue(observations.is_ignored_background_session(title='larkai-archive-extractor'))
        self.assertTrue(observations.is_ignored_background_session(title='<larkai-archive-extractor-task>'))
        self.assertTrue(observations.is_ignored_background_session(title='larkai-extractor-probe'))
        self.assertTrue(observations.is_ignored_background_session(title='TowerDirectVerify'))
        self.assertTrue(observations.is_ignored_background_session(
            prompt='你是问题档案整理器，请根据下方对话输出增量摘要 JSON。'
        ))
        self.assertTrue(observations.is_ignored_background_session(
            prompt='<USER_REQUEST>\n<larkai-archive-extractor-task>\n严禁调用任何工具\n</USER_REQUEST>'
        ))
        self.assertTrue(observations.is_ignored_background_session(
            prompt='<session-tag>larkai-archive-extractor</session-tag>\n整理以下记录'
        ))
        self.assertTrue(observations.is_ignored_background_session(title='tower-goal-distill-probe'))
        self.assertTrue(observations.is_ignored_background_session(title='tower-proposal-review-probe'))
        self.assertTrue(observations.is_ignored_background_session(title='Tower 会话目标蒸馏'))
        self.assertTrue(observations.is_ignored_background_session(title='Tower 方案前提质检'))
        self.assertTrue(observations.is_ignored_background_session(
            prompt='<Tower 会话目标蒸馏>\n这是只读目标蒸馏。'
        ))
        self.assertTrue(observations.is_ignored_background_session(
            prompt='<Tower 方案前提质检>\n仅审阅提供的提问、证据及草稿。'
        ))

        # Real human discussions about 问题档案 or Tower or board-created sessions must never be ignored
        self.assertFalse(observations.is_ignored_background_session(
            title='问题档案内容更新逻辑',
            prompt='看一下当前问题档案的内容更新逻辑是怎么样的',
        ))
        self.assertFalse(observations.is_ignored_background_session(
            title='为什么列表里多出 Tower 会话目标蒸馏',
            prompt='另一台 mac 升级后会话列表里多出 Tower 会话目标蒸馏，这符合预期吗',
        ))
        self.assertFalse(observations.is_ignored_background_session(title='tower建设'))
        self.assertFalse(observations.is_ignored_background_session(
            {'created_by_board': True, 'title': 'larkai-archive-extractor'},
        ))

    def test_isolated_app_data_dir_and_extractor_hooks_never_enter_board_and_existing_rows_prune(self):
        import antigravity_hook_dispatch
        import confirmation_gate

        gemini = self.root / 'gemini'
        (gemini / 'antigravity' / 'brain').mkdir(parents=True)
        isolated_root = self.root / 'isolated-agy-tmp' / 'brain'
        iso_native = '11111111-2222-4333-8444-555555555555'
        ephem_native = '22222222-3333-4444-8555-666666666666'
        human_native = '33333333-4444-4555-8666-777777777777'
        stale_ext_sid = '44444444-5555-4666-8777-888888888888'
        stale_probe_sid = '55555555-6666-4777-8888-999999999999'
        human_saved_sid = '66666666-7777-4888-8999-aaaaaaaaaaaa'

        iso_tpath = isolated_root / iso_native / '.system_generated' / 'logs' / 'transcript.jsonl'
        iso_tpath.parent.mkdir(parents=True)
        iso_tpath.write_text('{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","content":"hi"}\n', encoding='utf-8')

        human_tpath = gemini / 'antigravity' / 'brain' / human_native / '.system_generated' / 'logs' / 'transcript.jsonl'
        human_tpath.parent.mkdir(parents=True)
        human_tpath.write_text('{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","content":"看一下当前问题档案的内容更新逻辑是怎么样的"}\n', encoding='utf-8')

        with patch.object(paths, 'DATA_DIR', self.data), \
                patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'), \
                patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'), \
                patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'), \
                patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'), \
                patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'), \
                patch.object(session_hosts, 'DATA_DIR', self.data), \
                patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'), \
                patch.object(confirmation_gate, 'DATA_DIR', self.data), \
                patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'), \
                patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'), \
                patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'), \
                patch.object(core_board, 'observation_boundary', return_value=1), \
                patch.object(session_hosts, 'observed_sessions', return_value=[]):
            obs_path = self.data / 'observed-sessions.json'
            observations.upsert(obs_path, [
                {'session_id': stale_ext_sid, 'provider': 'antigravity', 'title': 'larkai-archive-extractor',
                 'status': 'completed', 'created_at': 10, 'updated_at': 20, 'last_activity_at': 20, 'app_unread': True},
                {'session_id': stale_probe_sid, 'provider': 'antigravity', 'title': 'larkai-extractor-probe',
                 'status': 'completed', 'created_at': 10, 'updated_at': 21, 'last_activity_at': 21, 'app_unread': True},
                {'session_id': human_saved_sid, 'provider': 'antigravity', 'title': '问题档案内容更新逻辑',
                 'cwd': '/Users/demo/LarkAI', 'status': 'completed', 'created_at': 10, 'updated_at': 22, 'last_activity_at': 22},
            ])

            board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
            self.addCleanup(board.server_close)

            # Startup prunes stale extractor/probe rows from memory AND SQLite while keeping human session
            self.assertNotIn(stale_ext_sid, board.sessions)
            self.assertNotIn(stale_probe_sid, board.sessions)
            self.assertIn(human_saved_sid, board.sessions)
            persisted = observations.read(obs_path)
            self.assertNotIn(stale_ext_sid, persisted)
            self.assertNotIn(stale_probe_sid, persisted)
            self.assertIn(human_saved_sid, persisted)

            handler = web_handler.Handler.__new__(web_handler.Handler)
            handler.server = board

            # 1. Isolated --app-data-dir hook is flagged and excluded
            ev_iso = antigravity_hook_dispatch.normalize({
                'hookEventName': 'Stop',
                'conversationId': iso_native,
                'lastUserInput': '<USER_REQUEST>任意后台总结任务</USER_REQUEST>',
                'transcriptPath': str(iso_tpath),
            }, gemini_home=gemini)
            self.assertTrue(ev_iso['isolated_background'])
            self.assertTrue(ev_iso['isolated_foreign_root'])
            with board.lock:
                out, wait, cont, sb = handler.antigravity_decide(ev_iso)
                handler.record_antigravity_activity(ev_iso, continuing=cont, standby_until=sb)
            self.assertNotIn(ev_iso['session_id'], board.sessions)

            # 2. Ephemeral hook (empty transcriptPath) is flagged and excluded
            ev_ephem = antigravity_hook_dispatch.normalize({
                'hookEventName': 'Stop',
                'conversationId': ephem_native,
                'lastUserInput': '<USER_REQUEST>ephemeral background run</USER_REQUEST>',
                'transcriptPath': '',
            }, gemini_home=gemini)
            self.assertTrue(ev_ephem['isolated_background'])
            self.assertFalse(ev_ephem['isolated_foreign_root'])
            with board.lock:
                out, wait, cont, sb = handler.antigravity_decide(ev_ephem)
                handler.record_antigravity_activity(ev_ephem, continuing=cont, standby_until=sb)
            self.assertNotIn(ev_ephem['session_id'], board.sessions)

            # 3. Normal human Antigravity conversation inside gemini_home about 问题档案 IS recorded
            ev_human = antigravity_hook_dispatch.normalize({
                'hookEventName': 'Stop',
                'conversationId': human_native,
                'cwd': '/Users/demo/LarkAI',
                'lastUserInput': '<USER_REQUEST>看一下当前问题档案的内容更新逻辑是怎么样的</USER_REQUEST>',
                'transcriptPath': str(human_tpath),
            }, gemini_home=gemini)
            self.assertFalse(ev_human['isolated_background'])
            with board.lock:
                out, wait, cont, sb = handler.antigravity_decide(ev_human)
                handler.record_antigravity_activity(ev_human, continuing=cont, standby_until=sb)
            self.assertIn(ev_human['session_id'], board.sessions)

            import antigravity_sessions as agy_sessions_mod
            empty_hook = {'hookEventName': 'PreInvocation', 'conversationId': human_native, 'transcriptPath': ''}
            with patch.object(agy_sessions_mod, 'GEMINI_HOME', gemini):
                self.assertFalse(antigravity_hook_dispatch.is_isolated_or_ephemeral_transcript(empty_hook, human_native))
                other_home = self.root / 'other-gemini'
                self.assertTrue(antigravity_hook_dispatch.is_isolated_or_ephemeral_transcript(
                    empty_hook, human_native, gemini_home=other_home,
                ))

            # 4. In-daemon `<larkai-archive-extractor-task>` / `.pbtxt` `title:"larkai-archive-extractor"`
            # is excluded immediately at SessionStart/PreInvocation, auto-archived on Antigravity LS,
            # and never sends a Feishu completion card!
            from http.server import BaseHTTPRequestHandler, HTTPServer
            from tatai.hosts.antigravity import app as agy_app
            from tatai.integrations.feishu.service import FeishuService

            archived_calls = []

            class _MockLSHandler(BaseHTTPRequestHandler):
                def do_POST(self):
                    length = int(self.headers.get('Content-Length') or 0)
                    body = json.loads(self.rfile.read(length).decode('utf-8'))
                    archived_calls.append((self.path, self.headers.get('x-antigravity-csrf-token'), body))
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(b'{"annotations":{"archived":true}}')

                def log_message(self, *_args):
                    pass

            ls_srv = HTTPServer(('127.0.0.1', 0), _MockLSHandler)
            self.addCleanup(ls_srv.server_close)
            self.addCleanup(ls_srv.shutdown)
            threading.Thread(target=ls_srv.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()

            daemon_dir = gemini / 'antigravity' / 'daemon'
            daemon_dir.mkdir(parents=True, exist_ok=True)
            (daemon_dir / f'hub_{ls_srv.server_port}.json').write_text(
                json.dumps({'pid': os.getpid(), 'httpPort': ls_srv.server_port, 'csrfToken': 'test-ls-csrf'}),
                encoding='utf-8',
            )
            with agy_app._bg_archive_lock:
                agy_app._ARCHIVED_BG_CONVERSATIONS.clear()
                agy_app._ARCHIVING_BG_INFLIGHT.clear()

            bg_native = '77777777-8888-4999-8aaa-bbbbbbbbbbbb'
            ann_dir = gemini / 'antigravity' / 'annotations'
            ann_dir.mkdir(parents=True, exist_ok=True)
            (ann_dir / f'{bg_native}.pbtxt').write_text('title:"larkai-archive-extractor"', encoding='utf-8')
            bg_tpath = gemini / 'antigravity' / 'brain' / bg_native / '.system_generated' / 'logs' / 'transcript.jsonl'
            bg_tpath.parent.mkdir(parents=True)
            bg_tpath.write_text(
                '{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","content":"<USER_REQUEST>\\n<larkai-archive-extractor-task>\\n严禁调用任何工具\\n</USER_REQUEST>"}\n',
                encoding='utf-8',
            )

            with patch.object(agy_sessions_mod, 'GEMINI_HOME', gemini):
                ev_start = antigravity_hook_dispatch.normalize({
                    'hookEventName': 'SessionStart',
                    'conversationId': bg_native,
                    'lsHttpPort': ls_srv.server_port,
                }, gemini_home=gemini)
                self.assertEqual(ev_start['annotation_title'], 'larkai-archive-extractor')
                with board.lock:
                    out, wait, cont, sb = handler.antigravity_decide(ev_start)
                    handler.record_antigravity_activity(ev_start, continuing=cont, standby_until=sb)
                self.assertNotIn(ev_start['session_id'], board.sessions)

                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not archived_calls:
                    time.sleep(0.02)
                self.assertEqual(len(archived_calls), 1)
                self.assertEqual(archived_calls[0][0], agy_app._ARCHIVE_RPC_ANNOTATIONS_PATH)
                self.assertEqual(archived_calls[0][1], 'test-ls-csrf')
                self.assertEqual(archived_calls[0][2], {
                    'cascadeId': bg_native,
                    'annotations': {'archived': True},
                    'mergeAnnotations': True,
                })

                # Also verify `<larkai-archive-extractor-task>` Stop hook without .pbtxt is blocked
                bg2_native = '88888888-9999-4aaa-8bbb-cccccccccccc'
                bg2_tpath = gemini / 'antigravity' / 'brain' / bg2_native / '.system_generated' / 'logs' / 'transcript.jsonl'
                bg2_tpath.parent.mkdir(parents=True)
                bg2_tpath.write_text(
                    '{"step_index":0,"type":"USER_INPUT","source":"USER_EXPLICIT","content":"<USER_REQUEST>\\n<larkai-archive-extractor-task>\\n严禁调用任何工具\\n</USER_REQUEST>"}\n',
                    encoding='utf-8',
                )
                ev_stop2 = antigravity_hook_dispatch.normalize({
                    'hookEventName': 'Stop',
                    'conversationId': bg2_native,
                    'lastUserInput': '<USER_REQUEST>\n<larkai-archive-extractor-task>\n严禁调用任何工具\n</USER_REQUEST>',
                    'transcriptPath': str(bg2_tpath),
                }, gemini_home=gemini)
                with board.lock:
                    out, wait, cont, sb = handler.antigravity_decide(ev_stop2)
                    handler.record_antigravity_activity(ev_stop2, continuing=cont, standby_until=sb)
                self.assertNotIn(ev_stop2['session_id'], board.sessions)

            # 5. Even if an extractor task somehow exists in board.sessions, FeishuService never sends a card
            feishu = FeishuService(board)
            fake_sid = '99999999-aaaa-4bbb-8ccc-dddddddddddd'
            board.sessions[fake_sid] = {
                'session_id': fake_sid,
                'provider': 'antigravity',
                'title': '<larkai-archive-extractor-task>',
                'status': 'completed',
                'observed_by_board': True,
                'created_at': time.time(),
                'updated_at': time.time(),
                'last_activity_at': time.time(),
            }
            visible_ids = {t['session_id'] for t in feishu._visible_sessions()}
            self.assertNotIn(fake_sid, visible_ids)
            self.assertIn(ev_human['session_id'], visible_ids)


if __name__=='__main__':unittest.main()
