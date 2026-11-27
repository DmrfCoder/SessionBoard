"""Observed display metadata survives restart without inventing host completion."""
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import server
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
            q=patch.object(server,name,value);q.start();self.addCleanup(q.stop)
        for q in [patch.object(server,'observation_boundary',return_value=1),
                  patch.object(server.session_hosts,'observed_sessions',return_value=[])]:
            q.start();self.addCleanup(q.stop)

    def board(self):
        board=server.Board(('127.0.0.1',0),server.Handler);self.boards.append(board)
        return board

    def test_hook_only_observation_survives_restart_and_remains_visible_without_rollout(self):
        first=self.board()
        handler=server.Handler.__new__(server.Handler);handler.server=first
        handler.record_plugin_activity({'hook_event_name':'UserPromptSubmit','session_id':SID,
            'turn_id':'original-turn','prompt':'Observed conversation','cwd':'/own/project'})
        self.assertTrue(self.path.is_file())
        first.record_rollout_event(SID,'task_complete',first.sessions[SID]['updated_at']+1,'original-turn')
        first.sessions[SID]['model']='model';first.save_observed_sessions()
        second=self.board()
        self.assertEqual(second.sessions[SID]['status'],'completed')
        self.assertEqual(second.sessions[SID]['title'],'Observed conversation')
        self.assertEqual(second.sessions[SID]['model'],'model')
        self.assertEqual(second.followups,{})
        handler.server=second;handler.path='/api/sessions';handler.headers={'Host':server.HOST}
        handler.send_json=Mock()
        with patch.object(server,'relay_connected',return_value=False),patch.object(server.session_hosts,'status',return_value={}):
            handler.do_GET()
        self.assertEqual([row['session_id'] for row in handler.send_json.call_args.args[1]['sessions']],[SID])

    def test_running_restore_waits_for_real_host_read_and_never_assumes_completion(self):
        observations.upsert(self.path,[item(status='running')])
        with patch.object(server,'native_session_idle') as check:
            board=self.board()
            check.assert_not_called()
        self.assertEqual(board.sessions[SID]['status'],'running')
        self.assertTrue(board.sessions[SID]['status_pending'])
        for failure in [NativeUnavailable('offline'),NativeBusy('busy')]:
            with patch.object(server,'native_session_idle',side_effect=failure):server.reconcile_observed_status(board)
            self.assertEqual(board.sessions[SID]['status'],'running')
        with patch.object(server,'native_session_idle',return_value=True) as check:
            server.reconcile_observed_status(board)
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
        with patch.object(server,'native_session_idle',side_effect=host_read):server.reconcile_observed_status(board)
        self.assertEqual(board.sessions[SID]['status'],'running')
        self.assertEqual(board.sessions[SID]['turn_id'],'new-turn')
        self.assertFalse(board.sessions[SID]['status_pending'])

    def test_only_display_metadata_is_persisted_and_subagents_are_removed(self):
        board=self.board()
        row=item();row.update(prompt='private prompt',messages=['private transcript'],
            delivery={'private':'business result'},bridge=object(),workflow_state='private state')
        board.sessions[SID]=row;board.save_observed_sessions()
        text=self.path.read_text()
        for forbidden in ['private prompt','private transcript','business result','private state','bridge','workflow_state']:
            self.assertNotIn(forbidden,text)
        board.sessions.pop(SID);board.excluded_sessions.add(SID);board.save_observed_sessions()
        self.assertNotIn(SID,observations.read(self.path))

    def test_metadata_refresh_does_not_prune_persisted_hook_only_sessions(self):
        observations.upsert(self.path,[item()]);board=self.board()
        with patch.object(server,'query_app_server',return_value=[{}]),patch.object(server.time,'sleep',side_effect=StopIteration):
            with self.assertRaises(StopIteration):server.refresh_display_metadata(board)
        self.assertIn(SID,board.sessions)
        self.assertIn(SID,observations.read(self.path))

    def test_restored_suggestion_is_removed_but_same_title_with_rollout_stays(self):
        observations.upsert(self.path,[dict(item(SID),title=SUGGESTION,last_event='Interrupt'),
                                       dict(item(OTHER),title=SUGGESTION,last_event='Interrupt')])
        server.SESSIONS_DIR.mkdir()
        (server.SESSIONS_DIR/f'rollout-{OTHER}.jsonl').write_text('{}\n')

        board=self.board()
        board.save_observed_sessions()

        self.assertEqual(set(board.sessions),{OTHER})
        self.assertEqual(set(observations.read(self.path)),{OTHER})

    def test_suggestion_hook_does_not_create_a_task(self):
        board=self.board()
        handler=server.Handler.__new__(server.Handler);handler.server=board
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

    def test_force_stop_and_active_app_native_id_persist_but_strip_from_api_sessions(self):
        row = dict(
            item(SID, status='completed', updated=500),
            provider='antigravity',
            board_force_stopped_at=500.25,
            active_app_native_id='11111111-2222-4333-8444-555555555555',
        )
        observations.upsert(self.path, [row])
        loaded = observations.read(self.path, restoring=True)
        self.assertEqual(loaded[SID]['board_force_stopped_at'], 500.25)
        self.assertEqual(loaded[SID]['active_app_native_id'], '11111111-2222-4333-8444-555555555555')

        board = self.board()
        self.assertEqual(board.sessions[SID]['board_force_stopped_at'], 500.25)
        self.assertEqual(board.sessions[SID]['active_app_native_id'], '11111111-2222-4333-8444-555555555555')

        handler = server.Handler.__new__(server.Handler)
        handler.server = board
        handler.path = '/api/sessions'
        handler.headers = {'Host': server.HOST}
        handler.send_json = Mock()
        with patch.object(server, 'relay_connected', return_value=False), \
                patch.object(server.session_hosts, 'status', return_value={}):
            handler.do_GET()
        serialized = handler.send_json.call_args.args[1]['sessions'][0]
        self.assertNotIn('board_force_stopped_at', serialized)
        self.assertNotIn('active_app_native_id', serialized)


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
        path=self.data/'observed-sessions.json';before=path.stat().st_mtime_ns
        again=importer.import_snapshot(self.snapshot,self.data,apply=True)
        self.assertEqual(again['added'],0);self.assertEqual(again['updated'],0)
        self.assertEqual(path.stat().st_mtime_ns,before)
        self.assertTrue(observations.read(path)[OTHER]['status_pending'])

    def test_old_import_never_replaces_newer_observation_or_imports_business_fields(self):
        observations.upsert(self.data/'observed-sessions.json',[dict(item(updated=100),title='Newer title')])
        row=item();row.update(messages=['body must not transfer'],workflow={'business':'must not transfer'})
        self.snapshot.write_text(json.dumps({'sessions':[row,item(OTHER)]}))
        importer.import_snapshot(self.snapshot,self.data,apply=True)
        saved=observations.read(self.data/'observed-sessions.json')
        self.assertEqual(saved[SID]['title'],'Newer title')
        self.assertIn(OTHER,saved)
        self.assertNotIn('must not transfer',(self.data/'observed-sessions.json').read_text())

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


if __name__=='__main__':unittest.main()
