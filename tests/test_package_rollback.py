"""Late installer failure restores only this project's reviewed plugin package."""
from contextlib import nullcontext
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import app_server_bridge
import project_install as install
import tunnel_control


class PackageRollbackTest(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name).resolve()
        self.home=self.root/'home';self.data=self.root/'board-data';self.project=self.root/'project'
        self.home.mkdir();self.data.mkdir();(self.project/'scripts').mkdir(parents=True)
        for name in ['server.py','service_control.py','service_runtime.py']:
            (self.project/'scripts'/name).write_text('# new runtime\n')
        (self.project/'README.md').write_text('Independent SessionBoard')
        self.write_package(self.project/'plugins/session-board','new package')
        self.plan=install.make_plan(self.project,self.data,self.home)
        self.package=self.plan['packages'][0]
        self.registration=Path(self.package['registration'])
        self.installed=Path(self.package['installed_root'])
        self.marketplace=Path(self.plan['marketplace'])
        self.other={'name':'unrelated-tool','source':{'source':'local','path':'./plugins/unrelated-tool'},'custom':'preserve'}
        self.marketplace.parent.mkdir(parents=True)
        self.marketplace.write_text(json.dumps({'name':'personal','plugins':[self.other]}))
        self.plugins={'unrelated-tool@personal':{'enabled':True}}
        self.old_runtime=None
        self.runtime={'root':None}
        self.calls=[];self.trusted=[]
        self.plist=self.root/'service.plist'

    def write_package(self,root,label):
        (root/'.codex-plugin').mkdir(parents=True)
        (root/'hooks').mkdir();(root/'scripts').mkdir()
        (root/'.codex-plugin/plugin.json').write_text(json.dumps({'name':'session-board','version':'1.0.0'}))
        (root/'hooks/hooks.json').write_text(json.dumps({'hooks':{'PreToolUse':[{'hooks':[
            {'type':'command','command':'python3 ${PLUGIN_ROOT}/scripts/hook.py'}]}]}}))
        (root/'scripts/hook.py').write_text(label)

    def existing_install(self,enabled=True):
        old_source=self.root/'old-source';self.write_package(old_source,'old package')
        files=install.file_manifest(old_source)
        self.old_snapshot=self.data/'runtime/plugin-packages/session-board'/install.manifest_hash(files)
        install.stage_tree(old_source,self.old_snapshot,files)
        self.registration.parent.mkdir(parents=True)
        self.registration.symlink_to(self.old_snapshot,target_is_directory=True)
        shutil.copytree(self.old_snapshot,self.installed)
        self.plugins['session-board@personal']={'enabled':enabled}
        registry=json.loads(self.marketplace.read_text())
        self.old_entry={'name':'session-board','source':{'source':'local','path':'./plugins/session-board'},'old_policy':'keep'}
        registry['plugins'].insert(0,self.old_entry);self.marketplace.write_text(json.dumps(registry))
        self.old_runtime=self.data/'runtime/releases/old-runtime'
        (self.old_runtime/'scripts').mkdir(parents=True)
        (self.old_runtime/'scripts/server.py').write_text('# old runtime\n')
        self.runtime['root']=str(self.old_runtime)
        install.atomic_json(Path(self.plan['locator']),{'root':str(self.old_runtime)})

    def config_state(self,home):
        return {'file':str(self.home/'.codex/config.toml'),'version':'fake','plugins':self.plugins.copy()}

    def config_write(self,home,edits,expected=None):
        for edit in edits:
            path=edit['keyPath']
            if path.startswith('plugins.'):
                plugin=json.loads(path[len('plugins.'):-len('.enabled')])
                self.assertEqual(plugin,'session-board@personal')
                self.plugins.setdefault(plugin,{})['enabled']=edit['value']
        return {'status':'ok'}

    def official_cli(self,command,**kwargs):
        self.calls.append(command)
        self.assertEqual(command[2:4],['add','session-board@personal'] if command[2]=='add' else ['remove','session-board@personal'])
        if command[2]=='add':
            source=self.registration.resolve()
            if self.installed.exists():shutil.rmtree(self.installed)
            shutil.copytree(source,self.installed)
            self.plugins['session-board@personal']={'enabled':True}
        else:
            if self.installed.exists():shutil.rmtree(self.installed)
            self.plugins.pop('session-board@personal',None)
        return SimpleNamespace(returncode=0,stdout='{}',stderr='')

    def service(self,plan,*args,**kwargs):
        old=self.runtime['root'];self.runtime['root']=plan['release_root']
        return {'changed':True,'previous_root':old,'fresh_install':old is None}

    def trust(self,plan):
        package=plan['packages'][0]
        self.trusted.append(package)
        self.assertEqual(package['plugin_id'],'session-board@personal')
        if package['content_hash']==self.package['content_hash']:
            raise install.InstallError('late Hook verification failed')
        install._verify_tree(Path(package['installed_root']),package['files'])
        self.assertEqual(self.registration.resolve(),self.old_snapshot)
        return [{'key':'session-board@personal:old-hook','trust':'trusted'}]

    def failed_apply(self):
        with patch.object(install.control,'startup_lock',return_value=nullcontext()),\
             patch.object(install.control,'_assert_idle'),\
             patch.object(install.control,'_plist_path',return_value=self.plist),\
             patch.object(install.control,'_launch_info',return_value=None),\
             patch.object(install,'config_state',side_effect=self.config_state),\
             patch.object(install,'config_write',side_effect=self.config_write),\
             patch.object(app_server_bridge,'resolve_codex_cli',return_value='/official/codex'),\
             patch.object(install.subprocess,'run',side_effect=self.official_cli),\
             patch.object(install,'migrate_service',side_effect=self.service),\
             patch.object(tunnel_control,'install',return_value={'changed':True}),\
             patch.object(tunnel_control,'restore'),\
             patch.object(install,'trust_reviewed_hooks',side_effect=self.trust):
            with self.assertRaisesRegex(install.InstallError,'late Hook verification') as failure:
                install.apply_plan(self.plan)
        return json.loads(Path(failure.exception.install_report).read_text())

    def test_tunnel_failure_part_way_restores_tunnel_with_runtime(self):
        self.existing_install()
        with patch.object(install.control,'startup_lock',return_value=nullcontext()),\
             patch.object(install.control,'_assert_idle'),\
             patch.object(install.control,'_plist_path',return_value=self.plist),\
             patch.object(install.control,'_launch_info',return_value=None),\
             patch.object(install,'config_state',side_effect=self.config_state),\
             patch.object(install,'config_write',side_effect=self.config_write),\
             patch.object(app_server_bridge,'resolve_codex_cli',return_value='/official/codex'),\
             patch.object(install.subprocess,'run',side_effect=self.official_cli),\
             patch.object(install,'migrate_service',side_effect=self.service),\
             patch.object(tunnel_control,'install',side_effect=RuntimeError('Bootstrap failed: 5')),\
             patch.object(tunnel_control,'restore') as restore:
            with self.assertRaisesRegex(RuntimeError,'Bootstrap failed'):
                install.apply_plan(self.plan)
        restore.assert_called_once()
        self.assertEqual(self.runtime['root'],str(self.old_runtime))

    def test_late_upgrade_failure_restores_old_runtime_registration_cache_and_exact_hook_plan(self):
        self.existing_install()
        report=self.failed_apply()
        self.assertEqual(self.runtime['root'],str(self.old_runtime))
        self.assertEqual(json.loads(Path(self.plan['locator']).read_text())['root'],str(self.old_runtime))
        self.assertEqual(self.registration.resolve(),self.old_snapshot)
        self.assertEqual((self.installed/'scripts/hook.py').read_text(),'old package')
        self.assertEqual([command[2] for command in self.calls],['add','add'])
        self.assertEqual(self.trusted[-1]['snapshot'],str(self.old_snapshot))
        self.assertTrue(self.plugins['session-board@personal']['enabled'])
        self.assertTrue(report['package_rollback']['ok'])
        registry=json.loads(self.marketplace.read_text())['plugins']
        self.assertIn(self.old_entry,registry);self.assertIn(self.other,registry)
        self.assertTrue(self.plugins['unrelated-tool@personal']['enabled'])

    def test_disabled_existing_package_returns_to_disabled_after_old_hook_trust(self):
        self.existing_install(enabled=False)
        self.failed_apply()
        self.assertFalse(self.plugins['session-board@personal']['enabled'])
        self.assertEqual((self.installed/'scripts/hook.py').read_text(),'old package')

    def test_late_fresh_failure_officially_removes_only_own_package_and_registration(self):
        report=self.failed_apply()
        self.assertEqual([command[2] for command in self.calls],['add','remove'])
        self.assertFalse(self.registration.is_symlink())
        self.assertFalse(self.installed.exists())
        self.assertNotIn('session-board@personal',self.plugins)
        self.assertEqual(json.loads(self.marketplace.read_text())['plugins'],[self.other])
        self.assertTrue(self.plugins['unrelated-tool@personal']['enabled'])
        self.assertEqual(report['package_rollback']['removed'],['session-board@personal'])

    def test_concurrent_foreign_registration_is_never_replaced_or_uninstalled(self):
        directory=self.root/'report';directory.mkdir()
        saved=install.snapshot_packages(self.plan,directory)
        install.register_packages(self.plan,directory)
        foreign=self.root/'another-registration';foreign.mkdir()
        self.registration.unlink();self.registration.symlink_to(foreign,target_is_directory=True)
        report={'packages_before':saved,'plugin_add_attempted':['session-board']}
        with patch.object(install.subprocess,'run') as cli:
            with self.assertRaisesRegex(install.InstallError,'concurrently'):
                install.rollback_packages(self.plan,directory,report)
        cli.assert_not_called();self.assertEqual(self.registration.resolve(),foreign)


if __name__=='__main__':unittest.main()
