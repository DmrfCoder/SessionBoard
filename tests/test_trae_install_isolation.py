"""TRAE installers own only their Hook paths, extension ID and user-data root."""
from contextlib import ExitStack, nullcontext
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import trae_integration as integration
import trae_native_install as native
import project_lifecycle as lifecycle
import service_control as control
import tunnel_control


class TraeInstallationIsolationTest(unittest.TestCase):
    def test_same_named_foreign_hook_and_unrelated_group_survive_own_update_and_removal(self):
        with tempfile.TemporaryDirectory() as temp:
            data=Path(temp)/'own';other=Path(temp)/'other'
            own='python3 '+str(data/'runtime/releases/old/scripts/trae_hook.py')
            foreign='python3 '+str(other/'runtime/releases/current/scripts/trae_hook.py')
            existing={'version':1,'hooks':{'Stop':[{'marker':'keep-group','hooks':[{'command':own},{'command':foreign},{'command':'echo keep'}]}]}}
            command='python3 -B '+str(data/'trae-hook-client.py')
            updated=integration.merge_hooks(existing,command,data)
            self.assertEqual(updated['hooks']['Stop'][0],{'marker':'keep-group','hooks':[{'command':foreign},{'command':'echo keep'}]})
            removed=integration.merge_hooks(updated,data=data)
            self.assertEqual(removed['hooks']['Stop'],[{'marker':'keep-group','hooks':[{'command':foreign},{'command':'echo keep'}]}])
            self.assertEqual(existing['hooks']['Stop'][0]['hooks'][0]['command'],own)

    def test_scoped_user_hook_update_preserves_other_workspace_registration(self):
        with tempfile.TemporaryDirectory() as temp:
            data=Path(temp)/'own';base='python3 -B '+str(data/'trae-hook-client.py')
            first=base+' --workspace /first';second=base+' --workspace /second'
            current={'hooks':{'Stop':[{'hooks':[{'command':first},{'command':second}]}]}}
            result=integration.merge_hooks(current,first,data,'/first')
            self.assertEqual(result['hooks']['Stop'][0]['hooks'],[{'command':second}])
            self.assertEqual(result['hooks']['Stop'][1]['hooks'][0]['command'],first)

    def test_user_scope_installs_stable_own_client_without_writing_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            home=Path(temp);data=home/'.codex'/integration.DATA_NAME;release=data/'runtime/releases/reviewed'
            (release/'scripts').mkdir(parents=True);(release/'scripts/trae_hook.py').write_text('pass')
            (data/'runtime-location.json').write_text(json.dumps({'root':str(release)}))
            workspace=home/'workspace';workspace.mkdir()
            value=integration.hook_plan(workspace,data,scope='user')
            self.assertEqual(len(value['files']),1)
            self.assertNotEqual(Path(value['files'][0]['path']),workspace/'.trae/hooks.json')
            result=integration.install_hooks(value)
            self.assertTrue(result['ok']);self.assertFalse((workspace/'.trae').exists())
            self.assertTrue((data/'trae-hook-client.py').is_file())
            config=json.loads(Path(value['files'][0]['path']).read_text())
            command=config['hooks']['Stop'][0]['hooks'][0]['command']
            self.assertIn(str(data/'trae-hook-client.py'),command)
            self.assertNotIn(str(ROOT),command)

    def test_native_uninstall_uses_only_own_extension_identity(self):
        foreign='foreign.other-original-session'
        with patch.object(native,'installed_extensions',side_effect=[{native.EXTENSION_ID:'old',foreign:'1'},{foreign:'1'}]),patch.object(native.subprocess,'run',return_value=SimpleNamespace(returncode=0,stderr='')) as cli:
            result=native.uninstall('/own/data')
        self.assertTrue(result['removed'])
        self.assertEqual(cli.call_args.args[0],[str(native.CLI),'--uninstall-extension',native.EXTENSION_ID])
        self.assertNotIn(foreign,cli.call_args.args[0])

    def test_failed_native_install_restores_own_workspace_authorization(self):
        with tempfile.TemporaryDirectory() as temp:
            data=Path(temp);config=data/'trae-native-workspaces.json';before=b'{"workspaces":["/prior"]}';config.write_bytes(before)
            with patch.object(native,'package',return_value='/fixture.vsix'),patch.object(native.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout='',stderr='failed')):
                with self.assertRaises(RuntimeError):native.apply('/new',data,'/unused.vsix')
            self.assertEqual(config.read_bytes(),before)

    def test_missing_native_chunk_blocks_install_before_cli_or_authorization(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root/'source'
            source.mkdir()
            app = root/'app'
            dist = app/'node_modules/@byted-icube/ai-modules-chat/dist'
            dist.mkdir(parents=True)
            content = b'verified native fixture'
            (dist/'index.mjs').write_bytes(content)
            sha = hashlib.sha256(content).hexdigest()
            (source/'contract.json').write_text(json.dumps({'files': {
                'index.mjs': sha,
                'missing-chunk.mjs': sha,
            }}))
            data = root/'data'
            output = root/'relay.vsix'
            with ExitStack() as stack:
                stack.enter_context(patch.object(native,'APP_ROOT',app))
                stack.enter_context(patch.object(native,'SOURCE',source))
                cli = stack.enter_context(patch.object(native.subprocess,'run'))
                with self.assertRaisesRegex(ValueError, '^TRAE 原生命令版本已变化，必须重新核验后再安装$'):
                    native.apply(root/'workspace',data,output)
            cli.assert_not_called()
            self.assertFalse(data.exists())
            self.assertFalse(output.exists())

    def test_service_only_uninstall_never_removes_trae_hooks_or_extension(self):
        with tempfile.TemporaryDirectory() as temp,ExitStack() as stack:
            data=Path(temp)/'data';data.mkdir()
            stack.enter_context(patch.object(control,'startup_lock',return_value=nullcontext()))
            stack.enter_context(patch.object(control,'_assert_idle'))
            stack.enter_context(patch.object(control,'_plist_path',return_value=Path(temp)/'absent.plist'))
            stack.enter_context(patch.object(control,'_listener_pids',return_value=[]))
            # The real tunnel uninstall would read ~/Library/LaunchAgents and call launchctl.
            stack.enter_context(patch.object(tunnel_control,'uninstall',return_value=False))
            idle=stack.enter_context(patch.object(integration,'ensure_idle'))
            shutdown=stack.enter_context(patch.object(integration,'shutdown'))
            remove=stack.enter_context(patch.object(integration,'uninstall'))
            lifecycle.uninstall(data,plugins=False)
            idle.assert_not_called();shutdown.assert_not_called();remove.assert_not_called()


if __name__=='__main__':unittest.main()


class RetainedTraeIntegrationRestoreTest(unittest.TestCase):
    def test_restore_preserves_scope_and_only_previously_enabled_native_channel(self):
        with tempfile.TemporaryDirectory() as temp:
            data=Path(temp)/'data';data.mkdir();first=Path(temp)/'one';second=Path(temp)/'two';first.mkdir();second.mkdir()
            (data/'trae-installations.json').write_text(json.dumps({'workspaces':[
                {'workspace':str(first),'scope':'user'},{'workspace':str(second),'scope':'project'}]}))
            (data/'trae-native-workspaces.json').write_text(json.dumps({'workspaces':[str(first)]}))
            with patch.object(integration,'hook_plan',side_effect=lambda workspace,data,**kw:{'workspace':str(workspace),**kw}) as plan,patch.object(integration,'install_hooks',return_value={'ok':True,'hooks_changed':[]}) as apply:
                result=integration.reinstall_registered(data)
            self.assertTrue(result['ok']);self.assertEqual(len(result['restored']),2)
            self.assertEqual([call.kwargs['native_channel'] for call in plan.call_args_list],[True,False])
            self.assertEqual([call.kwargs['scope'] for call in plan.call_args_list],['user','project'])
            self.assertEqual(apply.call_count,2)

    def test_missing_workspace_reports_incomplete_without_creating_or_installing(self):
        with tempfile.TemporaryDirectory() as temp:
            data=Path(temp)/'data';data.mkdir();missing=Path(temp)/'missing'
            (data/'trae-installations.json').write_text(json.dumps({'workspaces':[{'workspace':str(missing),'scope':'user'}]}))
            with patch.object(integration,'hook_plan') as plan,patch.object(integration,'install_hooks') as apply:
                result=integration.reinstall_registered(data)
            self.assertFalse(result['ok']);self.assertIn('no longer exists',result['failed'][0]['error'])
            self.assertFalse(missing.exists());plan.assert_not_called();apply.assert_not_called()

    def test_changed_native_contract_is_explicitly_not_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            data=Path(temp)/'data';data.mkdir();workspace=Path(temp)/'workspace';workspace.mkdir()
            (data/'trae-native-workspaces.json').write_text(json.dumps({'workspaces':[str(workspace)]}))
            with patch.object(integration,'hook_plan',side_effect=ValueError('Native host contract changed')) as plan,patch.object(integration,'install_hooks') as apply:
                result=integration.reinstall_registered(data)
            self.assertFalse(result['ok']);self.assertFalse(result['failed'][0]['restored'])
            self.assertIn('contract changed',result['failed'][0]['error']);apply.assert_not_called()
            self.assertTrue(plan.call_args.kwargs['native_channel'])

    def test_unconfigured_install_does_not_enable_any_integration(self):
        with tempfile.TemporaryDirectory() as temp,patch.object(integration,'hook_plan') as plan:
            result=integration.reinstall_registered(Path(temp))
        self.assertTrue(result['ok']);self.assertEqual(result['restored'],[]);plan.assert_not_called()

    def test_lifecycle_reports_partial_restore_as_failure_after_backend_install(self):
        from contextlib import redirect_stdout
        from io import StringIO
        def backend(args):
            print(json.dumps({'ok':True,'report':'backend receipt'}));return 0
        failed={'ok':False,'restored':[],'failed':[{'workspace':'missing','error':'missing'}]}
        output=StringIO()
        with patch.object(lifecycle.install,'main',side_effect=backend),patch.object(integration,'reinstall_registered',return_value=failed) as restore,redirect_stdout(output):
            code=lifecycle.install_with_integrations('/own/data')
        report=json.loads(output.getvalue());self.assertEqual(code,1);self.assertFalse(report['ok'])
        self.assertEqual(report['trae_restoration'],failed);restore.assert_called_once_with('/own/data')

    def test_failed_backend_install_does_not_restore_integrations(self):
        from contextlib import redirect_stdout
        from io import StringIO
        with patch.object(lifecycle.install,'main',return_value=1),patch.object(integration,'reinstall_registered') as restore,redirect_stdout(StringIO()):
            self.assertEqual(lifecycle.install_with_integrations('/own/data'),1)
        restore.assert_not_called()
