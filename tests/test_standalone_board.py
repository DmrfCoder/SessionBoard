"""Protect standalone boundaries and preserve the board's actual user actions."""
import ast
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import server
from tatai.core import board as core_board
from tatai.web import handler as web_handler
from tatai.web.handlers import followups as followup_handlers
import session_hosts
from tatai.hosts.codex import turns as codex_turns
from tatai.hosts.codex import watch as codex_watch
from tatai.core import prompts
from tatai import paths
import confirmation_gate as gate
import board_hook_dispatch
import feishu_bridge

SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6ae'
QUESTION = '继续核对当前实现'
ROOT = Path(__file__).resolve().parents[1]


class StandaloneBoardTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.patches = [patch.object(gate, 'DATA_DIR', self.data),
            patch.object(gate, 'SETTINGS_FILE', self.data/'settings.json'),
            patch.object(gate, 'PENDING_FILE', self.data/'pending.json'),
            patch.object(gate, 'LOCK_FILE', self.data/'confirmation.lock'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data/'hosts.sqlite3'),
            patch.object(session_hosts, 'owner', return_value={'provider': 'codex'}),
            patch.object(paths, 'DATA_DIR', self.data)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def handler(self, payload=None):
        handler = web_handler.Handler.__new__(web_handler.Handler)
        handler.read_browser_json = Mock(return_value=payload or {'prompt': QUESTION, 'client_request_id': 'board-test-request'})
        handler.send_json, handler.send_error = Mock(), Mock()
        handler.headers = {'Host': f'{paths.HOST}:{paths.PORT}'}
        handler.server = SimpleNamespace(lock=threading.Lock(), sessions={SID:{'status':'completed'}},
            followups={}, followup_requests={}, rollout_paths={}, update_followup=Mock(), record_followup_request=Mock())
        return handler

    def test_backend_has_no_archive_or_workflow_imports(self):
        tree = ast.parse((ROOT/'scripts/server.py').read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import): names.update(alias.name for alias in node.names)
            if isinstance(node, ast.ImportFrom): names.add(node.module)
        self.assertTrue({'context_manager','delivery','workflow_engine','workflow_transfer','plugin_hook_dispatch'}.isdisjoint(names))
        self.assertFalse(hasattr(server, 'with_topic_context'))

    def test_page_contains_only_board_actions(self):
        page = (ROOT/'assets/dashboard.html').read_text()
        for removed in ['delivery-panel', 'delivery-start', '/delivery', '档案背景', 'context_attached', 'refreshDelivery']:
            self.assertNotIn(removed, page)
        for preserved in ['new-task', 'photo-picker', 'question-panel', 'confirm-execute', 'model-select', 'quota-windows']:
            self.assertIn(preserved, page)

    def test_business_routes_are_not_accepted(self):
        for path in ['/api/sessions/'+SID+'/delivery','/api/delivery/'+SID,
                     '/api/workflow-transfer','/internal/topic-context','/internal/plugin-hooks/workflow']:
            for method in ['do_GET','do_POST']:
                handler = self.handler(); handler.path = path
                getattr(handler, method)()
                handler.send_error.assert_called_once_with(404)

    def test_plain_followup_is_exact_and_has_no_archive_side_effect(self):
        handler = self.handler()
        with patch.object(codex_turns, 'AppServerBridge') as bridge:
            handler.handle_followup(SID)
        self.assertEqual(bridge.call_args.args[1], prompts.with_reply_language(QUESTION))
        bridge.return_value.start.assert_called_once()
        self.assertEqual(handler.send_json.call_args.args[0], 202)
        self.assertNotIn('topic_turn_id', handler.server.followups[SID])

    def test_explicit_quote_is_validated_and_delivered_as_reference(self):
        quote = {'role':'assistant','text':'此前的结论','timestamp':None,'phase':'final_answer'}
        handler = self.handler({'prompt':QUESTION,'quote':quote,'client_request_id':'quoted-request'})
        with patch.object(followup_handlers,'read_transcript',return_value={'messages':[quote]}), patch.object(codex_turns,'AppServerBridge') as bridge:
            handler.handle_followup(SID)
        sent = bridge.call_args.args[1]
        self.assertEqual(prompts.presented_prompt(sent)[:2], (QUESTION,quote))
        self.assertEqual(handler.send_json.call_args.args[0], 202)

    def test_confirm_modify_cancel_and_execute_remain_board_owned(self):
        gate.set_enabled(SID, True)
        handler = self.handler()
        with patch.object(codex_turns,'AppServerBridge') as bridge:
            handler.handle_followup(SID)
        self.assertEqual(bridge.call_args.args[1],gate.make_confirmation_prompt(prompts.with_reply_language(QUESTION)))
        self.assertTrue(bridge.call_args.kwargs['read_only'])
        state = handler.server.followups[SID]
        handler.server.sessions[SID]['status'] = 'running'
        core_board.Board.update_followup(handler.server,SID,status='running',turn_id='board-preview')
        self.assertTrue(gate.should_block_tool(SID,'board-preview'))
        self.assertFalse(gate.should_block_tool(SID,'workflow-original-turn'))
        self.assertFalse(gate.should_block_tool(SID))
        core_board.Board.update_followup(handler.server,SID,status='completed')
        self.assertTrue(state['confirmation_pending'])
        self.assertFalse(gate.should_block_tool(SID,'board-preview'))
        handler.read_browser_json.return_value = {'decision':'confirm'}
        with patch.object(codex_turns,'AppServerBridge') as confirmed:
            handler.handle_confirmation_resolve(SID)
        self.assertEqual(confirmed.call_args.args[1],prompts.with_reply_language(QUESTION))
        self.assertFalse(confirmed.call_args.kwargs['read_only'])
        self.assertFalse(state['confirmation_pending'])
        core_board.Board.update_followup(handler.server,SID,status='completed')
        self.assertIsNone(gate.pending_board_request(SID))
        gate.begin_board_request(SID,QUESTION);gate.finish_board_restatement(SID)
        state.update(status='completed',confirmation_pending=True)
        handler.read_browser_json.return_value={'decision':'cancel'}
        handler.handle_confirmation_resolve(SID)
        self.assertIsNone(gate.pending_board_request(SID))

    def test_reply_language_note_is_sent_but_never_shown(self):
        sent = prompts.with_reply_language(QUESTION)
        self.assertTrue(sent.endswith('</board-reply-language>'))
        self.assertEqual(prompts.presented_prompt(sent)[:3], (QUESTION, None, None))
        self.assertEqual(prompts.presented_prompt(gate.make_confirmation_prompt(sent))[:3], (QUESTION, None, 'preview'))
        self.assertEqual(prompts.editable_prompt(sent), QUESTION)
        self.assertIsNone(prompts.editable_prompt(None))

    def test_ordinary_original_prompts_are_not_captured_by_board_settings(self):
        gate.set_enabled(SID,True)
        event={'session_id':SID,'hook_event_name':'UserPromptSubmit','turn_id':'ordinary-turn','prompt':'继续工作流'}
        self.assertIsNone(board_hook_dispatch.dispatch(event))
        self.assertIsNone(gate.pending_board_request(SID))
        gate.begin_board_request(SID,QUESTION)
        self.assertIsNone(board_hook_dispatch.dispatch(dict(event,hook_event_name='PreToolUse')))
        preview=dict(event,prompt=gate.make_confirmation_prompt(QUESTION),turn_id='board-preview')
        board_hook_dispatch.dispatch(preview)
        self.assertIsNotNone(board_hook_dispatch.dispatch(dict(preview,hook_event_name='PreToolUse')))
        self.assertIsNone(board_hook_dispatch.dispatch(dict(event,hook_event_name='PreToolUse')))

    def test_stop_hook_cannot_complete_a_turn_rejected_by_another_host_plugin(self):
        handler=self.handler()
        handler.read_plugin_json=Mock(return_value={
            'session_id':SID,'turn_id':'actual-turn','hook_event_name':'Stop'})
        handler.record_plugin_activity=Mock()
        handler.server.sessions[SID].update(status='running',turn_id='actual-turn',updated_at=1)
        handler.handle_board_hook()
        handler.record_plugin_activity.assert_not_called()
        self.assertEqual(handler.server.sessions[SID]['status'],'running')
        handler.server.excluded_sessions=set()
        core_board.Board.record_rollout_event(handler.server,SID,'task_complete',2,'actual-turn')
        self.assertEqual(handler.server.sessions[SID]['status'],'completed')

    def test_completed_confirmation_is_restored_after_server_restart(self):
        gate.set_enabled(SID,True);gate.begin_board_request(SID,QUESTION);gate.finish_board_restatement(SID)
        handler=self.handler();handler.path=f'/api/sessions/{SID}/followup'
        handler.do_GET()
        response=handler.send_json.call_args.args[1]['followup']
        self.assertTrue(response['confirmation_pending'])
        self.assertEqual(response['original_prompt'],QUESTION)

    def test_duplicate_uncertain_request_does_not_send_again(self):
        handler=self.handler();handler.server.followup_requests[f'{SID}:board-test-request']=1
        with patch.object(codex_turns,'AppServerBridge') as bridge:
            handler.handle_followup(SID)
        bridge.assert_not_called()
        self.assertTrue(handler.send_json.call_args.args[1]['delivery_uncertain'])

    def test_photo_prompt_restores_original_message_and_only_indexed_attachments(self):
        with patch.object(paths,'UPLOADS_DIR',self.data/'uploads'):
            path=paths.UPLOADS_DIR/SID/'abcdefghijklmnopqrstuvwx.png';path.parent.mkdir(parents=True);path.write_bytes(b'png')
            sent=prompts.image_prompt(QUESTION,[path])
            text, quote, stage, images=prompts.presented_prompt(sent)
            self.assertEqual(text,QUESTION);self.assertIsNone(quote)
            self.assertEqual(images,[{'url':f'/api/sessions/{SID}/uploads/abcdefghijklmnopqrstuvwx.png','alt':'图片 1'}])


class WaitingFollowupTest(unittest.TestCase):
    def setUp(self):
        class WaitingBridge(codex_watch.AppNativeBridge):
            def __init__(self):
                self.request_id='queued-board-request'
                self.start=Mock()
        self.bridge=WaitingBridge()
        self.state={'status':'waiting_session','not_sent':True,'bridge':self.bridge,
                    'client_request_id':self.bridge.request_id}
        self.board=SimpleNamespace(lock=threading.Lock(),followups={SID:self.state},update_followup=Mock())
        ready=patch.object(codex_watch,'relay_health',return_value={'status':'ready','app_connected':True})
        ready.start();self.addCleanup(ready.stop)

    def test_busy_original_host_is_not_retried(self):
        from app_native_bridge import NativeBusy
        with patch.object(codex_watch,'native_session_idle',side_effect=NativeBusy('busy')):
            codex_watch.retry_waiting_followups(self.board)
        self.bridge.start.assert_not_called()
        self.assertEqual(self.state['status'],'waiting_session')

    def test_idle_original_host_reuses_frozen_bridge_and_request_once(self):
        with patch.object(codex_watch,'native_session_idle',return_value=True) as idle:
            codex_watch.retry_waiting_followups(self.board)
            codex_watch.retry_waiting_followups(self.board)
        idle.assert_called_once_with(SID)
        self.bridge.start.assert_called_once()
        self.assertEqual(self.state['client_request_id'],'queued-board-request')
        self.assertEqual(self.state['status'],'starting')

    def test_uncertain_or_mismatched_request_never_redispatches(self):
        for field,value in [('not_sent',False),('client_request_id','other-request')]:
            before=dict(self.state)
            self.state[field]=value
            with patch.object(codex_watch,'native_session_idle',return_value=True) as idle:
                codex_watch.retry_waiting_followups(self.board)
            idle.assert_not_called();self.bridge.start.assert_not_called()
            self.state.update(before)

    def test_downstream_disconnected_never_queries_or_sends(self):
        with patch.object(codex_watch,'relay_health',return_value={'status':'reconnecting','app_connected':False}),patch.object(codex_watch,'native_session_idle') as idle:
            codex_watch.retry_waiting_followups(self.board)
        idle.assert_not_called();self.bridge.start.assert_not_called()


class CompletionReminderTest(unittest.TestCase):
    def test_running_to_completed_reminds_once_without_sending_historical_completions(self):
        with tempfile.TemporaryDirectory() as temporary:
            state=Path(temporary)/'state.json'
            message={'role':'assistant','phase':'final_answer','timestamp':'2026-11-10T01:00:00Z','text':'已完成'}
            with patch.object(feishu_bridge,'STATE_PATH',state),patch.object(feishu_bridge,'board',return_value={'sessions':[]}),patch.object(feishu_bridge.Notifier,'messages',return_value=[message]),patch.object(feishu_bridge.Notifier,'send') as send:
                notifier=feishu_bridge.Notifier({'profile':'test','chat_id':'test'})
                task={'session_id':SID,'status':'running'}
                notifier.scan_task(task)
                task['status']='completed';notifier.scan_task(task);notifier.scan_task(task)
                self.assertEqual(send.call_count,1)


if __name__=='__main__': unittest.main()
