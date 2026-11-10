"""Independent state roots, host admission and read-only host discovery."""
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS=Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0,str(SCRIPTS))
import app_native_bridge as native
import session_hosts
import trae_native_transport


class NativeIsolationTest(unittest.TestCase):
    def test_inherited_larkai_environment_cannot_redirect_independent_adapter_state(self):
        with tempfile.TemporaryDirectory() as temp:
            target=Path(temp)/'independent';other=Path(temp)/'other-project'
            env={**os.environ,'BOARD_DATA_DIR':str(target),'CONTEXT_DATA_DIR':str(other),
                 'NATIVE_RELAY_DATA_DIR':str(other),'PLUGIN_DATA':str(other),'PYTHONPATH':str(SCRIPTS)}
            code='import json,session_hosts,app_native_bridge;print(json.dumps([str(session_hosts.DATA_DIR),str(app_native_bridge.RELAY_SOCKET.parent)]))'
            result=json.loads(subprocess.check_output([sys.executable,'-c',code],env=env,text=True))
            self.assertEqual(result,[str(target),str(target)])
            self.assertFalse(target.exists());self.assertFalse(other.exists())

    def test_observed_sessions_is_read_only_and_does_not_create_absent_state(self):
        with tempfile.TemporaryDirectory() as temp:
            database=Path(temp)/'hosts.sqlite3'
            with patch.object(session_hosts,'DB',database):
                self.assertEqual(session_hosts.observed_sessions(),[])
                self.assertFalse(database.exists())
                sid=session_hosts.register('trae','0123456789abcdef01234567','/original')
                before=database.stat().st_mtime_ns
                result=session_hosts.observed_sessions()
                self.assertEqual(result[0]['session_id'],sid)
                self.assertEqual(result[0]['provider'],'trae')
                self.assertEqual(result[0]['cwd'],'/original')
                self.assertIsNone(result[0]['turn_id'])
                self.assertEqual(database.stat().st_mtime_ns,before)

    def test_native_busy_is_read_from_original_owner_and_never_sends(self):
        class Client:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def snapshot(self,sid):return {'turns':[{'turnId':'live','status':'inProgress'}]}
        with self.assertRaises(native.NativeBusy):native.native_session_idle('original',Client)
        with patch.object(native,'AppIPC',return_value=Client()),patch.object(native.socket,'socket') as socket:
            bridge=native.AppNativeBridge('original','followup',lambda *a,**k:None,None,None)
            with self.assertRaises(native.NativeBusy):bridge.dispatch()
            socket.assert_not_called()

    def test_unknown_owner_is_proven_unsent_and_does_not_take_over(self):
        class Client:
            def __enter__(self):raise native.QuestionError('offline')
            def __exit__(self,*args):pass
        with patch.object(native,'relay_thread_state',return_value={'ok':False}):
            with self.assertRaises(native.NativeUnavailable):native.native_session_idle('original',Client)
        bridge=native.AppNativeBridge('original','followup',lambda *a,**k:None,None,None,allow_fallback=True)
        self.assertFalse(bridge.allow_fallback)

    def test_completed_owner_allows_preparation_and_socket_names_are_project_specific(self):
        class Client:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def snapshot(self,sid):return {'turns':[{'turnId':'done','status':'completed'}]}
        self.assertTrue(native.native_session_idle('original',Client))
        self.assertTrue(trae_native_transport.socket_path('/original').startswith('/tmp/session-board-trae-'))


if __name__=='__main__':unittest.main()


class UnloadedOwnerTest(unittest.TestCase):
    def test_unloaded_original_chat_uses_only_own_app_companion_read(self):
        class Client:
            def __enter__(self):raise native.QuestionError('owner unloaded')
            def __exit__(self,*args):pass
        with patch.object(native,'relay_thread_state',return_value={'ok':True,'busy':False}) as read:
            self.assertTrue(native.native_session_idle('original',Client));read.assert_called_once_with('original')
        with patch.object(native,'relay_thread_state',return_value={'ok':True,'busy':True}):
            with self.assertRaises(native.NativeBusy):native.native_session_idle('original',Client)
