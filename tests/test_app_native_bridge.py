"""The desktop's explicit relay rejection may safely use App Server."""

from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import app_native_bridge


class NativeFallbackTest(unittest.TestCase):
    def setUp(self):
        self.idle = patch.object(app_native_bridge, 'native_session_idle', return_value=True)
        self.idle.start(); self.addCleanup(self.idle.stop)

    def test_explicit_rejection_never_changes_original_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript = Path(directory) / "rollout.jsonl"
            transcript.touch()
            changes = []
            bridge = app_native_bridge.AppNativeBridge(
                "01a0cc22-5b77-79c0-a3e5-82ec137d2007", "reviewed prompt",
                lambda _sid, **values: changes.append(values), transcript,
                Path(directory) / "app.log", allow_fallback=True)

            class Relay:
                def is_socket(self):
                    return True

            class Writer:
                calls = 0

                def __init__(self, *args, **kwargs):
                    self.changed = args[2]

                def run(self):
                    Writer.calls += 1
                    self.changed("01a0cc22-5b77-79c0-a3e5-82ec137d2007", status="completed")

            with patch.object(app_native_bridge, "RELAY_SOCKET", Relay()), \
                 patch.object(bridge, "dispatch", side_effect=app_native_bridge.NativeRejected("Invalid app tool request")), \
                 patch.object(app_native_bridge, "AppServerBridge", Writer):
                bridge.run()
            self.assertEqual(Writer.calls, 0)
            self.assertEqual(changes[-1]["status"], "failed")
            self.assertTrue(changes[-1]["not_sent"])

    def test_native_only_rejection_is_definitely_unsent_without_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript=Path(directory)/'rollout.jsonl';transcript.touch();changes=[]
            bridge=app_native_bridge.AppNativeBridge('01a0cc22-5b77-79c0-a3e5-82ec137d2007','reviewed prompt',
                lambda _sid,**values:changes.append(values),transcript,Path(directory)/'app.log',allow_fallback=False)
            with patch.object(app_native_bridge,'RELAY_SOCKET',type('Relay',(),{'is_socket':lambda self:True})()), \
                 patch.object(bridge,'dispatch',side_effect=app_native_bridge.NativeRejected('Invalid app tool request')), \
                 patch.object(app_native_bridge,'AppServerBridge') as fallback:
                bridge.run()
            fallback.assert_not_called()
            self.assertTrue(changes[-1]['not_sent'])
            self.assertEqual(changes[-1]['status'],'failed')

    def test_ambiguous_send_error_never_uses_second_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript=Path(directory)/'rollout.jsonl';transcript.touch();changes=[]
            bridge=app_native_bridge.AppNativeBridge('01a0cc22-5b77-79c0-a3e5-82ec137d2007','reviewed prompt',
                lambda _sid,**values:changes.append(values),transcript,Path(directory)/'app.log')
            with patch.object(app_native_bridge,'RELAY_SOCKET',type('Relay',(),{'is_socket':lambda self:True})()), \
                 patch.object(bridge,'dispatch',side_effect=RuntimeError('response timeout')), \
                 patch.object(app_native_bridge,'AppServerBridge') as fallback:
                bridge.run()
            fallback.assert_not_called()
            self.assertFalse(changes[-1]['not_sent'])

    def test_connection_refused_before_send_is_waiting_and_does_not_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            transcript=Path(directory)/'rollout.jsonl';transcript.touch();changes=[]
            token=Path(directory)/'token';token.write_text('fixture')
            bridge=app_native_bridge.AppNativeBridge('01a0cc22-5b77-79c0-a3e5-82ec137d2007','reviewed prompt',
                lambda _sid,**values:changes.append(values),transcript,Path(directory)/'app.log',allow_fallback=False)
            with patch.object(app_native_bridge,'RELAY_SOCKET',type('Relay',(),{'is_socket':lambda self:True,'__str__':lambda self:'fixture.sock'})()), \
                 patch.object(app_native_bridge,'TOKEN_FILE',token), \
                 patch.object(app_native_bridge.socket,'socket') as socket_factory, \
                 patch.object(app_native_bridge,'AppServerBridge') as fallback:
                client=socket_factory.return_value.__enter__.return_value
                client.connect.side_effect=ConnectionRefusedError('boot race')
                bridge.run()
                client.sendall.assert_not_called()
            fallback.assert_not_called()
            self.assertTrue(changes[-1]['not_sent'])
            self.assertEqual(changes[-1]['status'],'waiting_relay')

    def test_downstream_disconnected_is_waiting_and_event_id_is_transmitted(self):
        with tempfile.TemporaryDirectory() as directory:
            token=Path(directory)/'token';token.write_text('fixture')
            bridge=app_native_bridge.AppNativeBridge('01a0cc22-5b77-79c0-a3e5-82ec137d2007','prompt',
                lambda *args,**values:None,None,Path(directory)/'app.log',allow_fallback=False,request_id='event-12345')
            with patch.object(app_native_bridge,'TOKEN_FILE',token),patch.object(app_native_bridge.socket,'socket') as factory:
                client=factory.return_value.__enter__.return_value
                client.recv.return_value=b'{"ok":false,"sent":false,"unavailable":true,"error":"App restarting"}\n'
                with self.assertRaises(app_native_bridge.NativeUnavailable):bridge.dispatch()
                self.assertIn(b'"requestId": "event-12345"',client.sendall.call_args.args[0])

    def test_receipt_is_bound_to_frozen_prompt_and_corruption_is_not_proof_of_unsent(self):
        import hashlib,json
        with tempfile.TemporaryDirectory() as directory:
            relay=Path(directory)/'relay.sock';folder=Path(directory)/'native-receipts';folder.mkdir()
            payload={'threadId':'thread','prompt':'中文 prompt'}
            digest=hashlib.sha256(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
            file=folder/'event-proof.json';file.write_text(json.dumps({'hash':digest,'result':{'sent':False,'unavailable':True}}))
            with patch.object(app_native_bridge,'RELAY_SOCKET',relay):
                self.assertFalse(app_native_bridge.dispatch_receipt('event-proof','thread','中文 prompt')['sent'])
                self.assertIsNone(app_native_bridge.dispatch_receipt('event-proof','thread','different'))
                file.write_text('broken');self.assertIsNone(app_native_bridge.dispatch_receipt('event-proof','thread','中文 prompt'))

    def test_invalid_receipt_after_send_remains_ambiguous(self):
        with tempfile.TemporaryDirectory() as directory:
            token=Path(directory)/'token';token.write_text('fixture')
            bridge=app_native_bridge.AppNativeBridge('01a0cc22-5b77-79c0-a3e5-82ec137d2007','reviewed prompt',
                lambda *args,**values:None,None,Path(directory)/'app.log',allow_fallback=False)
            with patch.object(app_native_bridge,'TOKEN_FILE',token),patch.object(app_native_bridge.socket,'socket') as socket_factory:
                socket_factory.return_value.__enter__.return_value.recv.return_value=b'bad receipt\n'
                with self.assertRaises(RuntimeError) as error:bridge.dispatch()
                self.assertNotIsInstance(error.exception,app_native_bridge.NativeUnavailable)


class NativeTurnLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'rollout.jsonl'
        self.changes = []
        self.clock = 0
        self.bridge = app_native_bridge.AppNativeBridge(
            'fixture-thread', 'reviewed prompt', lambda _sid, **v: self.changes.append(v),
            self.path, Path(self.temp.name) / 'app.log', allow_fallback=False,
            request_id='event-fixture')
        self.append('event_msg', {'type': 'task_started', 'turn_id': 'current-turn'})
        self.append('response_item', {
            'type': 'function_call_output', 'namespace': 'codex_app',
            'name': 'send_message_to_thread',
            'output': '<codex_delegation><input>reviewed prompt</input></codex_delegation>',
            'internal_chat_message_metadata_passthrough': {'turn_id': 'current-turn'}})

    def append(self, kind, payload):
        with self.path.open('a') as stream:
            stream.write(json.dumps({'type': kind, 'payload': payload}) + '\n')

    def ended(self, kind='task_complete'):
        self.append('event_msg', {'type': kind, 'turn_id': 'current-turn'})

    def observe(self, steps, health=None, run=False):
        remaining = iter(steps)

        def tick(_delay):
            try:
                self.clock, operation = next(remaining)
            except StopIteration:
                self.fail('monitor did not stop at the expected lifecycle transition')
            if operation:
                operation()

        with patch.object(app_native_bridge.time, 'monotonic', side_effect=lambda: self.clock), \
             patch.object(app_native_bridge.time, 'sleep', side_effect=tick), \
             patch.object(app_native_bridge, 'relay_health', side_effect=health or
                          (lambda: {'status': 'ready', 'app_connected': True})) as probe:
            if run:
                with patch.object(app_native_bridge, 'RELAY_SOCKET',
                                  type('Relay', (), {'is_socket': lambda self: True})()), \
                     patch.object(self.bridge, 'dispatch') as dispatch, \
                     patch.object(app_native_bridge, 'dispatch_receipt', return_value={'sent':True}), \
                     patch.object(app_native_bridge, 'AppServerBridge') as fallback:
                    self.bridge.run()
                dispatch.assert_called_once_with()
                fallback.assert_not_called()
            else:
                self.bridge.wait_for_turn(self.path, 0)
            return probe

    def test_long_build_is_not_failed_at_one_hour_and_dispatches_only_once(self):
        self.observe([(3601, lambda: self.append('response_item', {'type': 'function_call_output'})),
                      (7201, self.ended)], run=True)
        self.assertEqual(self.changes[-1]['status'], 'completed')
        self.assertFalse(any(v['status'] == 'failed' for v in self.changes))

    def test_waiting_for_human_with_no_new_output_can_exceed_one_hour(self):
        self.observe([(7201, None), (14401, None), (14402, self.ended)])
        self.assertEqual(self.changes[-1]['status'], 'completed')

    def test_long_running_turn_abort_remains_failed_without_redispatch(self):
        self.observe([(7201, lambda: self.ended('turn_aborted'))], run=True)
        self.assertEqual(self.changes[-1]['status'], 'failed')
        self.assertIn('中断', self.changes[-1]['error'])
        self.assertFalse(self.changes[-1].get('not_sent'))

    def test_missing_delegated_turn_still_has_bounded_start_wait(self):
        self.path.write_text('')
        with self.assertRaisesRegex(RuntimeError, '尚未看到对应回合'):
            self.observe([(61, None)])

    def test_newer_turn_does_not_prove_original_completion(self):
        with self.assertRaisesRegex(RuntimeError, '出现更新'):
            self.observe([(1, lambda: self.append('event_msg',
                          {'type': 'task_started', 'turn_id': 'newer-turn'}))])

    def test_completed_original_turn_can_be_followed_by_new_turn(self):
        def finish_and_start():
            self.ended()
            self.append('event_msg', {'type': 'task_started', 'turn_id': 'newer-turn'})
        self.observe([(1, finish_and_start)])
        self.assertEqual(self.changes[-1]['status'], 'completed')

    def test_relay_probe_is_periodic_and_short_disconnects_recover(self):
        responses = iter([{'status': 'reconnecting', 'app_connected': False},
                          {'status': 'ready', 'app_connected': True},
                          {'status': 'reconnecting', 'app_connected': False},
                          {'status': 'ready', 'app_connected': True}])
        probe = self.observe([(1, None), (29, None), (30, None), (60, None),
                              (91, None), (121, None), (122, self.ended)],
                             health=lambda: next(responses))
        self.assertEqual(probe.call_count, 4)
        self.assertEqual(self.changes[-1]['status'], 'completed')

    def test_persistent_app_disconnect_does_not_leave_zombie_running(self):
        self.observe([(30, None), (60, None), (90, None)], run=True,
                     health=lambda: {'status': 'reconnecting', 'app_connected': False})
        self.assertEqual(self.changes[-1]['status'], 'failed')
        self.assertEqual(self.changes[-1]['error'], app_native_bridge.CONNECTION_LOST_ERROR)
        self.assertFalse(self.changes[-1]['not_sent'])

    def test_missing_rollout_after_acceptance_is_bounded_and_never_resent(self):
        self.observe([(1, self.path.unlink), (62, None)], run=True)
        self.assertEqual(self.changes[-1]['status'], 'failed')
        self.assertIn('持续无法读取', self.changes[-1]['error'])
        self.assertFalse(self.changes[-1]['not_sent'])

    def test_transient_rollout_read_error_can_recover(self):
        backup = self.path.with_suffix('.saved')
        def hide():
            self.path.rename(backup)
        def restore():
            backup.rename(self.path)
            self.ended()
        self.observe([(1, hide), (20, restore)])
        self.assertEqual(self.changes[-1]['status'], 'completed')

    def test_rollout_replacement_is_not_treated_as_same_turn(self):
        def replace():
            original = self.path.read_bytes()
            self.path.rename(self.path.with_suffix('.old'))
            self.path.write_bytes(original)
        with self.assertRaisesRegex(RuntimeError, '记录已替换'):
            self.observe([(1, replace)])

    def test_rollout_truncation_is_not_treated_as_same_turn(self):
        with self.assertRaisesRegex(RuntimeError, '记录已截断'):
            self.observe([(1, lambda: self.path.write_bytes(b''))])


if __name__ == "__main__":
    unittest.main()
