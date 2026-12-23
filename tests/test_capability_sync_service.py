from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from tatai.core.capability_sync import CapabilitySyncService, board_capability_sync, git_engine, models, plugins_cli_rules, scanner


class CapabilitySyncServiceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='tower-capability-service-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.remotes = {}
        for scope in models.SCOPES:
            remote = self.root / f'{scope}.git'
            subprocess.run(
                ['git', 'init', '--quiet', '--bare', '--initial-branch=main', str(remote)],
                check=True, capture_output=True,
            )
            self.remotes[scope] = remote
        self.a = self.peer('a')
        self.b = self.peer('b')
        self.c = self.peer('c')

    def peer(self, name):
        home = self.root / name / 'home'
        home.mkdir(parents=True)
        service = CapabilitySyncService(data_dir=self.root / name / 'data', home=home)
        self.addCleanup(service.stop)
        return service

    def repos(self, scopes=models.SCOPES):
        return {scope: {'url': str(self.remotes[scope]), 'enabled': True} for scope in scopes}

    def configure(self, peer, scopes=models.SCOPES):
        result = peer.update_config({'enabled': True, 'repos': self.repos(scopes),
                                     'poll_interval_sec': 0.15, 'debounce_sec': 0.08})
        self.assertTrue(result['ok'], result)

    def initialize(self, peer, **plan):
        result = peer.init_apply({'repos': self.repos(), **plan})
        self.assertTrue(result['ok'], result)
        return result

    def skill(self, peer, host, name, text):
        path = peer.home / models.HOST_SKILL_DIRS[host] / name / 'SKILL.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path.parent

    def canonical(self, peer, scope, name):
        return peer.root / 'repos' / scope / 'skills' / name

    def await_sync(self, peer, predicate):
        event = threading.Event()

        def on_change():
            if predicate():
                event.set()

        peer.on_change = on_change
        peer.start()
        if not predicate() and not event.wait(8):
            state = models.load_state(peer.data_dir)
            self.fail(f"Expected automatic update after {state.get('last_trigger')}")

    def test_fingerprint_deduplicates_roots_and_skips_virtual_environments(self):
        from tatai.core.capability_sync import service as module
        root = self.a.home / 'skills'
        root.mkdir()
        (root / 'keep.md').write_text('capability')
        for name in ('.venv', 'venv', '.pytest_cache', '.mypy_cache', '.ruff_cache'):
            folder = root / name
            folder.mkdir()
            (folder / 'ignored').write_text('noise')
        (root / 'linked').symlink_to(self.b.home, target_is_directory=True)
        with patch.object(self.a, '_host_roots', return_value={'a': root, 'b': root}), \
             patch.object(module.scanner, '_RULE_PATHS', {}), \
             patch.object(module.os, 'scandir', wraps=os.scandir) as scan:
            signature = self.a._fingerprint({})
        self.assertEqual(scan.call_count, 1)
        self.assertIn(str(root / 'keep.md'), signature)
        self.assertIn(str(root / 'linked'), signature)
        self.assertFalse(any('/.venv/' in key or key.endswith('/.venv') for key in signature))
        self.a._stopping.set()
        self.assertEqual(self.a._fingerprint({}), {})

    def test_fingerprint_continues_after_unreadable_or_disappearing_paths(self):
        from tatai.core.capability_sync import service as module
        root = self.a.home / 'skills'
        root.mkdir()
        (root / 'good.md').write_text('keep')
        bad = root / 'unreadable'
        bad.mkdir()
        missing = self.a.home / 'missing-root'
        scandir, lstat = os.scandir, os.lstat
        def scan(path):
            if str(path) == str(bad):
                raise PermissionError('unreadable directory')
            return scandir(path)
        def read_stat(path):
            if str(path) == str(missing):
                raise OSError('root changed during scan')
            return lstat(path)
        with patch.object(self.a, '_host_roots', return_value={'root': root, 'missing': missing}), \
             patch.object(module.scanner, '_RULE_PATHS', {}), \
             patch.object(module.os, 'scandir', side_effect=scan), \
             patch.object(module.os, 'lstat', side_effect=read_stat):
            signature = self.a._fingerprint({})
        self.assertIn(str(root / 'good.md'), signature)
        self.assertIn(str(bad), signature)
        self.assertNotIn(str(missing), signature)

    def test_watch_does_not_clear_wake_after_wait_returns(self):
        from tatai.core.capability_sync import service as module
        config = models.load_config(self.a.data_dir)
        config.update(enabled=True, auto_sync=True, poll_interval_sec=300)
        config['repos'] = self.repos()
        waits = []
        clear = self.a._wake.clear
        clears = []
        def reset():
            clears.append(len(waits))
            clear()
        def wait(timeout):
            waits.append(timeout)
            if len(waits) == 1:
                # An external update arrives at the end of this wait, before the next iteration.
                self.a._revision += 1
                self.a._wake.set()
            else:
                self.a._stopping.set()
        def load(_):
            self.assertEqual(clears, list(range(len(waits) + 1)))
            return config
        with patch.object(module.models, 'load_config', side_effect=load), \
             patch.object(self.a, '_fingerprint', return_value={}), \
             patch.object(self.a, 'sync_now') as sync, \
             patch.object(self.a._wake, 'clear', side_effect=reset), \
             patch.object(self.a._wake, 'wait', side_effect=wait):
            self.a._watch()
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(clears, [0, 1])

    def test_due_local_sync_restores_normal_timeout(self):
        from tatai.core.capability_sync import service as module
        config = models.load_config(self.a.data_dir)
        config.update(enabled=True, auto_sync=True, poll_interval_sec=300, debounce_sec=2)
        config['repos'] = self.repos()
        clock = [0.]
        waits = []

        def wait(timeout):
            waits.append(timeout)
            clock[0] += timeout
            if len(waits) == 3:
                self.a._stopping.set()

        with patch.object(module.models, 'load_config', return_value=config), \
             patch.object(module.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(module.time, 'time', side_effect=lambda: clock[0]), \
             patch.object(self.a._wake, 'wait', side_effect=wait), \
             patch.object(self.a, '_fingerprint', side_effect=[{}, {'edit': 1}, {'edit': 1}]), \
             patch.object(self.a, 'sync_now') as sync:
            self.a._watch()
        self.assertEqual([call.kwargs['trigger'] for call in sync.call_args_list], ['poll', 'local_change'])
        self.assertEqual(waits, [module.LOCAL_WATCH_INTERVAL, 2, module.LOCAL_WATCH_INTERVAL])

    def test_watch_scans_outside_lock_and_respects_local_interval(self):
        from tatai.core.capability_sync import service as module
        for interval, expected in ((300, 15.0), (0.15, 0.15)):
            with self.subTest(interval=interval):
                peer = self.peer('watch-' + str(interval))
                config = models.default_config() if hasattr(models, 'default_config') else models.load_config(peer.data_dir)
                config.update(enabled=True, auto_sync=True, poll_interval_sec=interval, debounce_sec=0.08)
                config['repos'] = self.repos()
                scanning, release, read_done = threading.Event(), threading.Event(), threading.Event()
                def fingerprint(_):
                    scanning.set()
                    self.assertTrue(release.wait(3))
                    return {}
                def wait(timeout):
                    self.assertEqual(timeout, expected)
                    peer._stopping.set()
                reader = None
                with patch.object(module.models, 'load_config', return_value=config), \
                     patch.object(peer, '_fingerprint', side_effect=fingerprint), \
                     patch.object(peer, 'sync_now'), patch.object(peer._wake, 'wait', side_effect=wait):
                    thread = threading.Thread(target=peer._watch)
                    thread.start()
                    try:
                        self.assertTrue(scanning.wait(3))
                        reader = threading.Thread(target=lambda: (peer.get_status(), read_done.set()))
                        reader.start()
                        self.assertTrue(read_done.wait(1), 'status blocked by fingerprint')
                    finally:
                        release.set()
                        thread.join(3)
                        if reader is not None:
                            reader.join(3)
                    self.assertFalse(thread.is_alive())

    def assert_backup(self, peer, host, name, text):
        backups = list((peer.root / 'dedup-backups').glob(f'run-*/{host}/{name}/SKILL.md'))
        self.assertTrue(backups)
        self.assertEqual(backups[0].read_text(encoding='utf-8'), text)

    def test_pull_only_polls_and_projects_remote_add_edit_and_delete(self):
        scope = 'personal'
        self.initialize(self.a)
        local = self.skill(self.b, 'agents', 'local-only', '# Local')
        repos = {scope: {**self.repos((scope,))[scope], 'sync_mode': 'pull_only'}}
        expected = {'ok': False, 'error': 'repo_pull_only', 'scope': scope}
        plan = {'assignments': [{'scope': scope, 'name': local.name}]}
        self.assertEqual(self.b.init_apply({'repos': repos, **plan}), expected)
        self.assertFalse(models.load_config(self.b.data_dir)['enabled'])

        def remote_head():
            return git_engine._oid(self.remotes[scope], 'refs/heads/main')

        def consume():
            head = remote_head()
            with patch.object(git_engine, '_push', wraps=git_engine._push) as push:
                result = self.b.sync_now(trigger='poll')
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['repos'][scope]['push_attempts'], 0)
            self.assertEqual(result['repos'][scope]['local_commit'], head)
            self.assertEqual(remote_head(), head)
            self.assertTrue(all(call.kwargs.get('status') is True for call in push.call_args_list))

        with patch.object(self.b, '_init_branch', side_effect=AssertionError('unexpected branch setup')):
            result = self.b.init_apply({'repos': repos})
        self.assertTrue(result['ok'], result)
        with patch.object(self.b, '_fingerprint', side_effect=AssertionError('unexpected local watch')):
            self.await_sync(self.b, lambda: self.b.get_status().get('last_trigger') == 'poll')
            self.b.stop()

        self.assertTrue(self.a.create_skill('shared', scope, '# First')['ok'])
        consume()
        projected = self.b._host_roots()['codex'] / 'shared' / 'SKILL.md'
        self.assertEqual(projected.read_text(), '# First')
        self.skill(self.b, 'claude', 'new-local', '# New local')
        canonical = self.canonical(self.a, scope, 'shared')
        (canonical / 'SKILL.md').write_text('# Edited')
        self.assertTrue(self.a.sync_now()['ok'])
        consume()
        self.assertEqual(projected.read_text(), '# Edited')
        shutil.rmtree(canonical)
        self.assertTrue(self.a.sync_now()['ok'])
        consume()
        self.assertFalse(projected.parent.is_symlink())
        self.assertTrue(local.is_dir())
        self.assertFalse(self.canonical(self.b, scope, 'local-only').exists())
        self.assertFalse(self.canonical(self.b, scope, 'new-local').exists())
        self.assertFalse((self.b.root / 'quarantine.json').exists())

        self.assertEqual(self.b.create_skill('new', scope, '# New'), expected)
        self.assertEqual(self.b.rollback(scope, remote_head()), expected)
        self.assertEqual(self.b.resolve_conflict(scope, 'skills/shared', 'keep_local'), expected)
        self.assertEqual(self.b.init_apply(plan), expected)
        models.save_quarantine({local.name: {'name': local.name}}, self.b.data_dir)
        self.assertEqual(self.b.resolve_quarantine(local.name, scope), expected)
        self.assertTrue(self.b.resolve_quarantine(local.name, 'dismiss')['ok'])

    def test_pull_only_publish_denial_preserves_remote_devices(self):
        self.initialize(self.a)
        scope = 'personal'
        self.configure(self.b, (scope,))
        self.assertTrue(self.b.update_config({'repos': {scope: {'sync_mode': 'pull_only'}}})['ok'])
        with patch.object(git_engine, 'publish_device_status', return_value={
            'ok': False, 'auth_error': True, 'error': 'auth_error',
        }):
            self.assertTrue(self.b.sync_now()['ok'])
        repo = self.b.get_devices()['repos'][scope]
        self.assertTrue(repo['available'])
        self.assertEqual(repo['status_publish_error'], 'auth_error')
        devices = {row['device_id']: row for row in repo['devices']}
        self.assertIn(models.ensure_device_identity(self.a.data_dir), devices)
        self.assertEqual(devices[models.ensure_device_identity(self.b.data_dir)]['sync_mode'], 'pull_only')

    def test_default_data_dir_resolves_symlinked_home_and_projects_to_shared_root(self):
        self.initialize(self.a)
        self.assertTrue(self.a.create_skill('shared', 'company', '# Shared')['ok'])
        home_alias = self.root / 'home-link'
        home_alias.symlink_to(self.b.home)
        shared = self.b._host_roots()['agents']
        shared.mkdir(parents=True)
        alias = self.b._host_roots()['codex']
        alias.parent.mkdir()
        alias.symlink_to(shared)
        with patch.object(models.paths, 'DATA_DIR', home_alias / 'data'):
            peer = CapabilitySyncService(home=home_alias)
            self.assertEqual(peer.root, self.b.home / 'data/capability-sync')
            self.configure(peer, ('company',))
            result = peer.sync_now()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['dedup']['errors'], [])
        self.assertEqual((alias / 'shared/SKILL.md').read_text(), '# Shared')

    def test_unsupported_cli_is_healthy_even_with_previous_backoff(self):
        self.write_cli_recipe(self.a)
        state = {'cli_backoff': {'personal/mock-tool': {'retry_after': time.time() + 3600}}}
        repos = self.repos(('personal',))
        with patch.object(plugins_cli_rules.sys, 'platform', 'linux'), \
                patch.object(plugins_cli_rules, '_run') as runner:
            for apply_changes in (False, True):
                result = self.a._reconcile_clis(plugins_cli_rules, repos, state, apply_changes=apply_changes)
                self.assertTrue(result['ok'])
                recipe, = result['scopes']['personal']['recipes']
                self.assertEqual((recipe['status'], recipe['message']), ('not_applicable', 'unsupported_platform'))
                self.assertEqual(self.a._cli_summary(result['scopes']['personal']), {'not_applicable': 1})
            runner.assert_not_called()
        self.assertEqual(state['cli_backoff'], {})

    def test_initialize_separate_empty_remotes_and_consolidate_existing_skills(self):
        internal = self.skill(self.a, 'codex', 'team-skill', '# Team workflow\n')
        self.skill(self.a, 'claude', 'team-skill', '# Team workflow\n')
        generic = self.skill(self.a, 'agents', 'generic-skill', '# Generic\n')
        self.skill(self.a, 'agents', 'lark-sample', '# Supplied by CLI\n')
        upstream = self.skill(self.a, 'claude', 'lark-sample', '# Supplied by CLI\n')
        preview = self.a.init_preview()
        self.assertEqual(len(preview['duplicate_groups']), 2)
        result = self.initialize(self.a, company=['team-skill'], personal=['generic-skill'])
        self.assertTrue(internal.is_symlink())
        self.assertTrue(generic.is_symlink())
        self.assertEqual(internal.resolve(), self.canonical(self.a, 'company', 'team-skill'))
        self.assertEqual(generic.resolve(), self.canonical(self.a, 'personal', 'generic-skill'))
        self.assertEqual(upstream.resolve(), self.a.home / '.agents/skills/lark-sample')
        self.assertTrue(upstream.is_symlink())
        self.assertFalse(self.canonical(self.a, 'personal', 'team-skill').exists())
        self.assertGreaterEqual(result['dedup']['cleaned_count'], 4)
        self.assert_backup(self.a, 'codex', 'team-skill', '# Team workflow\n')
        self.assert_backup(self.a, 'claude', 'lark-sample', '# Supplied by CLI\n')
        status = self.a.get_status()
        codex = status['host_reload_boundary']['codex']
        self.assertEqual(codex['skill']['value'], 'explicit_catalog_refresh')
        self.assertEqual(codex['skill']['current_conversation'], 'unverified')
        self.assertEqual(codex['skill_symlink_dedup']['evidence'], 'measured')

    def test_explicit_waiver_syncs_unchanged_skill_and_expires_on_peer_edit(self):
        self.skill(self.a, 'agents', 'other-skill', '# Other\n')
        self.initialize(self.a, company=['other-skill'])
        source = self.skill(self.a, 'agents', 'test-skill', '# Tests\n')
        contents = b'const token = "fixture-password";\n'
        (source / 'sample.js').write_bytes(contents)
        self.assertTrue(self.a.sync_now()['ok'])
        denied = self.a.resolve_quarantine('test-skill', 'company')
        self.assertEqual(denied['error'], 'safety_gate')
        result = self.a.resolve_quarantine('test-skill', {'scope': 'company', 'allow_heuristic_waiver': True})
        self.assertTrue(result['ok'] and result['sync']['ok'], result)
        waiver = self.a._repo('company') / 'waivers/skills--test-skill.json'
        record = json.loads(waiver.read_bytes())
        self.assertEqual(record['asset'], 'skills/test-skill')
        self.assertEqual(set(record['files']), {'sample.js'})
        for host_dir in models.HOST_SKILL_DIRS.values():
            link = self.a.home / host_dir / 'test-skill'
            self.assertTrue(link.is_symlink())
            self.assertEqual((link / 'sample.js').read_bytes(), contents)

        self.configure(self.b, ('company',))
        self.assertTrue(self.b.sync_now()['ok'])
        self.assertEqual((self.b._repo('company') / 'waivers' / waiver.name).read_bytes(), waiver.read_bytes())
        (self.canonical(self.b, 'company', 'other-skill') / 'SKILL.md').write_text('# Updated\n')
        self.assertTrue(self.b.sync_now()['ok'])
        changed = self.canonical(self.b, 'company', 'test-skill') / 'sample.js'
        changed.write_bytes(contents + b' ')
        denied = self.b.sync_now()
        self.assertEqual(denied['repos']['company']['error'], 'safety_gate')
        remote_bytes = git_engine._output(self.remotes['company'], 'show', 'main:skills/test-skill/sample.js')
        self.assertEqual(remote_bytes, contents)

    def test_explicit_waiver_cannot_import_hard_credentials_or_personal_company_references(self):
        self.initialize(self.a)
        hard = self.skill(self.a, 'agents', 'hard', '# Hard\n')
        (hard / 'sample.txt').write_text('token=ghp_' + 'a' * 24)
        internal = self.skill(self.a, 'agents', 'internal', '# bytedcli\n')
        (internal / 'sample.txt').write_text('token=fixture-secret')
        self.assertTrue(self.a.sync_now()['ok'])
        for name, scope in (('hard', 'company'), ('internal', 'personal')):
            result = self.a.resolve_quarantine(name, {'scope': scope, 'allow_heuristic_waiver': True})
            self.assertEqual(result['error'], 'safety_gate')
            self.assertFalse((self.a._repo(scope) / 'waivers').exists())

    def test_preview_and_probe_do_not_wait_for_sync_lock(self):
        self.skill(self.a, 'codex', 'local-skill', '# Local\n')
        with ThreadPoolExecutor(max_workers=2) as executor:
            with self.a._lock:
                preview = executor.submit(self.a.init_preview)
                probe = executor.submit(self.a.probe_repo, str(self.remotes['company']))
                self.assertEqual([entry['name'] for entry in preview.result(timeout=3)['skills']], ['local-skill'])
                self.assertEqual(probe.result(timeout=3)['error'], 'missing_branch')

    def test_initialize_imports_skill_with_only_a_valid_local_symlink(self):
        target = self.a.home / 'independent' / 'clever-ai'
        target.mkdir(parents=True)
        (target / 'SKILL.md').write_text('# Local only\n', encoding='utf-8')
        link = self.a.home / '.codex/skills/clever-ai'
        link.parent.mkdir(parents=True)
        link.symlink_to(target, target_is_directory=True)
        result = self.initialize(self.a, personal=['clever-ai'])
        self.assertTrue(result['imports'][0]['ok'])
        self.assertEqual(link.resolve(), self.canonical(self.a, 'personal', 'clever-ai'))
        self.assertTrue((target / 'SKILL.md').is_file())

    def test_initialize_rejects_external_symlink_and_symlinked_skill_document(self):
        outside = self.skill(self.b, 'agents', 'outside', '# Outside\n')
        link = self.a.home / '.codex/skills/outside'
        link.parent.mkdir(parents=True)
        link.symlink_to(outside, target_is_directory=True)
        invalid = self.a.home / 'extra/invalid'
        invalid.mkdir(parents=True)
        (invalid / 'description.md').write_text('# File\n', encoding='utf-8')
        (invalid / 'SKILL.md').symlink_to('description.md')
        (link.parent / 'invalid').symlink_to(invalid, target_is_directory=True)
        result = self.a.init_apply({
            'repos': self.repos(('personal',)), 'personal': ['outside', 'invalid'],
        })
        self.assertFalse(result['ok'])
        self.assertEqual({row['name']: row['error'] for row in result['imports']}, {
            'outside': 'asset_missing', 'invalid': 'unsafe_asset_path',
        })
        self.assertEqual(link.resolve(), outside)
        self.assertEqual(self.a._assets('personal'), {})

    def test_poll_waits_for_initial_branch_then_projects_on_first_pull(self):
        self.configure(self.a, ('personal',))
        duplicates = [self.skill(self.a, host, 'shared-skill', '# Same\n') for host in ('agents', 'codex')]
        result = self.a.sync_now(trigger='poll')
        self.assertEqual(result['repos']['personal']['error'], 'missing_branch')
        self.assertFalse(models.load_quarantine(self.a.data_dir))
        self.assertFalse((self.a.root / 'dedup-backups').exists())
        self.assertTrue(all(path.is_dir() and not path.is_symlink() for path in duplicates))
        self.assertEqual(git_engine._output(self.remotes['personal'], 'for-each-ref', 'refs/heads'), b'')
        self.assertFalse(models.load_state(self.a.data_dir)['repos']['personal']['available'])

        self.skill(self.b, 'agents', 'shared-skill', '# Same\n')
        self.initialize(self.b, personal=['shared-skill'])
        result = self.a.sync_now(trigger='poll')
        self.assertTrue(result['repos']['personal']['files_synced'], result)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['dedup']['duplicate_count'], 0)
        self.assertTrue(all(path.resolve() == self.canonical(self.a, 'personal', 'shared-skill')
                            for path in duplicates))

    def test_peers_automatically_discover_each_others_edits(self):
        self.initialize(self.a)
        self.configure(self.a)
        self.configure(self.b)
        local_copy = self.skill(self.b, 'codex', 'shared', '# Shared version 1\n')
        created = self.a.create_skill('shared', 'personal', '# Shared version 1\n')
        self.assertTrue(created['sync']['ok'], created)
        self.assertEqual(self.remote_skill('personal', 'shared'), '# Shared version 1\n', created['sync']['repos'])
        self.await_sync(self.b, local_copy.is_symlink)
        self.assertEqual(local_copy.resolve(), self.canonical(self.b, 'personal', 'shared'))
        self.assert_backup(self.b, 'codex', 'shared', '# Shared version 1\n')
        through_host = self.a.home / '.claude/skills/shared/SKILL.md'
        through_host.write_text('# Shared version 2\n', encoding='utf-8')
        self.await_sync(self.a, lambda: self.a.get_status()['last_trigger'] in ('local_change', 'poll')
                        and self.remote_skill('personal', 'shared') == '# Shared version 2\n')
        self.await_sync(self.b, lambda: (local_copy / 'SKILL.md').read_text() == '# Shared version 2\n')
        changed = self.b.create_skill('from-b', 'company', '# Draft A\n')
        self.assertTrue(changed['sync']['ok'], changed)
        self.await_sync(self.a, lambda: self.canonical(self.a, 'company', 'from-b').is_dir())
        (self.b.home / '.agents/skills/from-b/SKILL.md').write_text('# Draft B\n', encoding='utf-8')
        self.await_sync(self.a, lambda: (self.canonical(self.a, 'company', 'from-b') / 'SKILL.md')
                        .read_text() == '# Draft B\n')
        self.assertFalse(self.canonical(self.a, 'personal', 'from-b').exists())

    def remote_skill(self, scope, name):
        result = subprocess.run(['git', '--git-dir', str(self.remotes[scope]), 'show',
                                 f'main:skills/{name}/SKILL.md'], capture_output=True, text=True)
        return result.stdout if result.returncode == 0 else None

    def test_unattributed_skill_stays_local_until_explicit_choice(self):
        self.initialize(self.a)
        self.configure(self.b)
        source = self.skill(self.a, 'trae', 'scratch', '# Scratch\n')
        result = self.a.sync_now()
        self.assertTrue(result['ok'], result)
        self.assertFalse(source.is_symlink())
        self.assertEqual([row['name'] for row in self.a.get_assets()['quarantine']], ['scratch'])
        self.assertIsNone(self.remote_skill('company', 'scratch'))
        self.assertIsNone(self.remote_skill('personal', 'scratch'))
        choice = self.a.resolve_quarantine('scratch', 'personal')
        self.assertTrue(choice['sync']['ok'], choice)
        self.assertEqual(self.remote_skill('personal', 'scratch'), '# Scratch\n', choice['sync']['repos'])
        self.assertEqual(self.a.get_assets()['quarantine'], [])
        self.assertEqual(source.resolve(), self.canonical(self.a, 'personal', 'scratch'))
        self.await_sync(self.b, lambda: self.canonical(self.b, 'personal', 'scratch').is_dir())

    def test_single_repository_device_never_reads_company_status(self):
        self.initialize(self.a)
        self.assertTrue(self.a.create_skill('company-only', 'company', '# Private asset\n')['sync']['ok'])
        self.configure(self.b)
        self.assertTrue(self.b.sync_now()['ok'])
        self.configure(self.c, ('personal',))
        self.assertTrue(self.c.sync_now()['ok'])
        devices = self.c.get_devices()
        self.assertEqual(devices['repos']['company']['status'], 'unavailable')
        self.assertEqual(devices['repos']['company']['visibility'], 'unavailable')
        self.assertEqual(len(devices['devices']), 3)
        for row in devices['devices']:
            self.assertFalse(row['repos']['company']['available'])
            self.assertTrue(row['repos']['personal']['available'])
        self.assertFalse((self.c.root / 'repos/company').exists())
        self.assertNotIn('company-only', repr(self.c.get_assets()))

    def test_uninstall_only_removes_owned_links_and_can_restore_a_backup(self):
        self.initialize(self.a)
        local = self.skill(self.a, 'codex', 'managed', '# Shared\n')
        unrelated = self.skill(self.a, 'trae', 'unrelated', '# Keep me\n')
        foreign = self.a.home / '.codex/skills/user-link'
        foreign.symlink_to(unrelated)
        synced = self.a.create_skill('managed', 'personal', '# Shared\n')['sync']
        self.assertTrue(synced['ok'], synced)
        self.assertTrue(local.is_symlink())
        result = self.a.uninstall(restore_backup_dir=synced['dedup']['backup_path'])
        self.assertTrue(result['ok'], result)
        self.assertFalse(local.is_symlink())
        self.assertEqual((local / 'SKILL.md').read_text(), '# Shared\n')
        self.assertFalse((self.a.home / '.claude/skills/managed').is_symlink())
        self.assertTrue(foreign.is_symlink())
        self.assertEqual((unrelated / 'SKILL.md').read_text(), '# Keep me\n')
        self.assertFalse(self.a.get_status()['config']['enabled'])

    def test_personal_safety_gate_stops_only_the_affected_repository(self):
        self.initialize(self.a)
        local = self.canonical(self.a, 'personal', 'do-not-publish')
        local.mkdir(parents=True)
        (local / 'SKILL.md').write_text('References https://code.byted.org/MyTeam\n', encoding='utf-8')
        created = self.a.create_skill('company-safe', 'company', '# Internal\n')['sync']
        self.assertFalse(created['ok'])
        self.assertTrue(created['repos']['company']['ok'])
        self.assertEqual(created['repos']['personal']['error'], 'safety_gate')
        self.assertIsNone(self.remote_skill('personal', 'do-not-publish'))
        self.assertIn('personal', models.load_pending_publish(self.a.data_dir))
        self.assertTrue((local / 'SKILL.md').exists())

    def test_declared_skill_and_managed_rule_edits_sync_without_quarantine(self):
        self.initialize(self.a)
        self.configure(self.b)
        declared = self.skill(self.a, 'codex', 'declared', '---\ntower_sync_scope: personal\n---\n# Declared\n')
        rules = self.a.root / 'repos/personal/rules/global.md'
        rules.parent.mkdir(parents=True)
        rules.write_text('Use concise replies.\n', encoding='utf-8')
        local_rule = self.b.home / '.codex/AGENTS.md'
        local_rule.parent.mkdir(parents=True)
        local_rule.write_text('Unmanaged local guidance.\n', encoding='utf-8')
        first = self.a.sync_now()
        self.assertTrue(first['ok'], first)
        self.assertTrue(declared.is_symlink())
        self.assertEqual(self.a.get_assets()['quarantine'], [])
        self.assertTrue(self.b.sync_now()['ok'])
        text = local_rule.read_text()
        self.assertIn('Unmanaged local guidance.', text)
        self.assertIn('Use concise replies.', text)
        local_rule.write_text(text.replace('Use concise replies.', 'Use short sentences.'), encoding='utf-8')
        second = self.b.sync_now()
        self.assertTrue(second['ok'], second)
        self.assertTrue(self.a.sync_now()['ok'])
        self.assertEqual(rules.read_text(), 'Use short sentences.\n')
        self.assertIn('Unmanaged local guidance.', local_rule.read_text())

    def test_board_attaches_one_service(self):
        class Board:
            pass
        board = Board()
        self.assertIs(board_capability_sync(board), board_capability_sync(board))

    def test_unreadable_repo_invalidates_its_cached_devices(self):
        self.initialize(self.a)
        self.assertTrue(self.a.get_devices()['repos']['company']['available'])
        with patch('tatai.core.capability_sync.service.git_engine.fetch_device_statuses',
                   side_effect=OSError):
            self.a.sync_now()
        self.assertEqual(self.a.get_devices()['repos']['company']['devices'], [])
        self.assertEqual(self.a.get_devices()['devices'], [])

    def test_status_publish_failure_keeps_local_snapshot_until_recovery(self):
        scope = 'company'
        repos = {scope: {'url': str(self.remotes[scope])}}
        payload = {'scope': scope, 'timestamp': 20, 'files_synced': 'current',
                   'version': 'current', 'skills_count': 16, 'clis_count': 4}
        stale = {'device_id': 'local', 'scope': scope, 'timestamp': 10,
                 'files_synced': None, 'skills_count': 0, 'clis_count': 0}
        other = {**stale, 'device_id': 'other'}
        state = {}
        with patch.object(git_engine, 'fetch_device_statuses', return_value=[stale, other]), \
                patch.object(git_engine, 'publish_device_status') as publish:
            publish.return_value = {'ok': False, 'error': 'branch_protected'}
            self.a._refresh_devices(state, scope, repos[scope], payload, 'local', {})
            expected = {**payload, 'device_id': 'local', 'status_publish_error': 'branch_protected'}
            view = self.a._get_devices(state, repos)
            self.assertEqual(view['repos'][scope]['status_publish_error'], 'branch_protected')
            self.assertEqual(view['repos'][scope]['devices'], [other, expected])
            local = next(row for row in view['devices'] if row['device_id'] == 'local')['repos'][scope]
            self.assertEqual(local, {**expected, 'status': 'available',
                                     'visibility': 'available', 'available': True})

            publish.return_value = {'ok': True}
            self.a._refresh_devices(state, scope, repos[scope], payload, 'local', {})
            view = self.a._get_devices(state, repos)
            self.assertNotIn('status_publish_error', view['repos'][scope])
            self.assertEqual(view['repos'][scope]['devices'], [other, {**payload, 'device_id': 'local'}])

            publish.return_value = {'ok': False, 'error': 'auth_error', 'auth_error': True}
            self.a._refresh_devices(state, scope, repos[scope], payload, 'local', {})
            view = self.a._get_devices(state, repos)
            self.assertFalse(view['repos'][scope]['available'])
            self.assertEqual(view['devices'], [])

    def test_concurrent_edit_after_initial_scan_is_blocked_and_reported(self):
        self.initialize(self.a)
        self.assertTrue(self.a.create_skill('checked-skill', 'personal', '# Original\n')['sync']['ok'])
        file = self.canonical(self.a, 'personal', 'checked-skill') / 'SKILL.md'
        file.write_text('# Approved draft\n')
        initial_gate = self.a._gate

        def edit_after_scan(scope, assets, old):
            blocked = initial_gate(scope, assets, old)
            if scope == 'personal':
                self.assertFalse(blocked)
                file.write_text('Use bits-cli for this step.\n')
            return blocked

        with patch.object(self.a, '_gate', side_effect=edit_after_scan):
            result = self.a.sync_now()
        personal = result['repos']['personal']
        self.assertTrue(personal['gate_blocked'], result)
        self.assertEqual(personal['push_attempts'], 0)
        self.assertEqual(self.remote_skill('personal', 'checked-skill'), '# Original\n')
        stored = models.load_state(self.a.data_dir)['repos']['personal']
        self.assertEqual(stored['gate_report'], personal['gate_report'])
        self.assertEqual(file.read_text(), 'Use bits-cli for this step.\n')

    def write_cli_recipe(self, peer, scope='personal'):
        directory = peer.root / 'repos' / scope / 'clis'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'mock-tool.json').write_text(json.dumps({
            'name': 'mock-tool', 'scope': scope, 'manager': 'brew', 'package': 'mock-tool',
            'min_version': '1.2.0', 'auth_check_cmd': ['mock-tool', 'auth', 'status'],
        }))

    def test_automatic_cli_backoff_skips_probe_and_manual_refresh_rechecks(self):
        self.initialize(self.a)
        self.write_cli_recipe(self.a)
        state = models.load_state(self.a.data_dir)
        state['cli_backoff'] = {'personal/mock-tool': {
            'next_retry_at': time.time() + 3600, 'status': {'status': 'error', 'auth_ok': False},
        }}
        models.save_state(state, self.a.data_dir)
        self.a.is_idle_fn = lambda: True

        def run(argv, *, timeout):
            return subprocess.CompletedProcess(argv, 0, 'mock-tool 1.3.0', '')

        with patch.object(plugins_cli_rules.sys, 'platform', 'darwin'), \
                patch.object(plugins_cli_rules, '_run', side_effect=run) as runner:
            self.assertTrue(self.a.sync_now(trigger='poll')['ok'])
            runner.assert_not_called()
            asset = self.a.get_assets()['clis'][0]
            self.assertEqual(asset['message'], 'retry_deferred')
            self.assertEqual(asset['auth_ok'], False)
            status = self.a.reconcile_clis(apply_changes=False)
            self.assertEqual(runner.call_count, 2)
        self.assertEqual(status['scopes']['personal']['recipes'][0]['status'], 'ready')
        asset = self.a.get_status()['inventory']['clis'][0]
        self.assertEqual({key: asset[key] for key in ('name', 'status', 'installed_version', 'min_version', 'auth_ok', 'message')},
                         {'name': 'mock-tool', 'status': 'ready', 'installed_version': '1.3.0',
                          'min_version': '1.2.0', 'auth_ok': True, 'message': 'cli_ready'})

    def test_dual_scope_extras_project_and_publish_only_subscribed_snapshot_details(self):
        self.initialize(self.a)
        for scope in models.SCOPES:
            checkout = self.a.root / 'repos' / scope
            rules = checkout / 'rules' / 'global.md'
            rules.parent.mkdir(parents=True, exist_ok=True)
            rules.write_text(f'Rule for {scope}\n')
            plugin = checkout / 'plugins' / f'{scope}-example' / 'plugin.json'
            plugin.parent.mkdir(parents=True)
            plugin.write_text(json.dumps({'name': f'{scope}-example', 'host': 'antigravity'}))
        self.write_cli_recipe(self.a)
        canonical = self.canonical(self.a, 'personal', 'demo')
        canonical.mkdir(parents=True)
        (canonical / 'SKILL.md').write_text('# Demo\n')
        self.configure(self.b, ('personal',))

        def run(argv, *, timeout):
            return subprocess.CompletedProcess(argv, 0, '1.3.0', '')

        with patch.object(plugins_cli_rules, '_run', side_effect=run):
            result = self.a.sync_now()
            self.assertTrue(result['ok'], result)
            result = self.b.sync_now()
            self.assertTrue(result['ok'], result)
        dual = (self.a.home / '.gemini/GEMINI.md').read_text()
        self.assertIn('Rule for company', dual)
        self.assertIn('Rule for personal', dual)
        personal = (self.b.home / '.gemini/GEMINI.md').read_text()
        self.assertIn('Rule for personal', personal)
        self.assertNotIn('Rule for company', personal)
        self.assertTrue((self.b.home / '.gemini/config/plugins/personal-example').exists())
        self.assertFalse((self.b.home / '.gemini/config/plugins/company-example').exists())
        peer_id = models.ensure_device_identity(self.a.data_dir)
        peer = next(row for row in self.b.get_devices()['devices'] if row['device_id'] == peer_id)
        snapshot = peer['repos']['personal']
        self.assertEqual(snapshot['skills'], [{'name': 'demo', 'scope': 'personal', 'status': 'synced'}])
        self.assertEqual(snapshot['plugins'], [{'name': 'personal-example', 'scope': 'personal', 'status': 'synced'}])
        self.assertEqual(snapshot['clis'], [{'name': 'mock-tool', 'scope': 'personal', 'status': 'ready'}])
        self.assertFalse(peer['repos']['company']['available'])
        self.assertNotIn('company-example', repr(peer))

    def test_assets_and_preview_describe_capabilities_without_describing_status(self):
        self.skill(self.a, 'agents', 'demo', '---\ndescription: Review changes.\n---\n')
        self.initialize(self.a, personal=['demo'])
        self.skill(self.a, 'agents', 'local-demo', '# Local\n\nRead service logs.')
        plugin = self.a._repo('personal') / 'plugins/sample/plugin.json'
        plugin.parent.mkdir(parents=True)
        plugin.write_text('{"name":"sample","displayName":"Sample","description":"Inspect logs."}')
        local = self.a.home / '.gemini/config/plugins/sample'
        local.mkdir(parents=True)
        (local / 'plugin.json').write_text('{"name":"sample","description":"Local edits."}')
        self.assertTrue(self.a.sync_now()['ok'])
        with patch.object(scanner, 'describe_capability', side_effect=AssertionError('status read descriptions')):
            status = self.a.get_status()
        self.assertNotIn('description', status['inventory']['skills'][0])
        assets = self.a.get_assets()
        self.assertEqual(assets['inventory']['skills'][0]['summary'], 'Review changes.')
        self.assertEqual(assets['quarantine'][0]['description'], 'Read service logs.')
        row = assets['inventory']['plugins'][0]
        self.assertEqual((row['status'], row['reason'], row['hosts'], row['title'], row['summary']),
                         ('error', 'unmanaged_plugin', ['antigravity'], 'Sample', 'Inspect logs.'))
        published = git_engine.fetch_device_statuses(self.a._repo('personal'), repo_url=str(self.remotes['personal']))
        self.assertEqual(published[0]['plugins'], [{
            'name': 'sample', 'scope': 'personal', 'status': 'error', 'reason': 'unmanaged_plugin',
        }])
        preview = self.a.init_preview()['suggestions']['personal']
        self.assertEqual(next(row for row in preview if row['name'] == 'local-demo')['summary'],
                         'Read service logs.')

    def test_snapshot_truncates_details_without_losing_counts(self):
        entries = {f'skills/测试-{index}-{"a" * 80}/SKILL.md': ('100644', '0' * 40)
                   for index in range(1500)}
        with patch.object(git_engine, '_entries', return_value=entries):
            payload = self.a._device_payload(
                'personal', {'baseline': {'commit': '0' * 40}, 'files_synced': True},
                models.load_config(self.a.data_dir), {}, {}, {},
            )
        self.assertEqual(payload['skills_count'], 1500)
        self.assertTrue(payload['details_truncated'])
        self.assertGreater(len(payload['skills']), 0)
        self.assertLessEqual(len(json.dumps({**payload, 'device_id': 'a' * 128}, ensure_ascii=True)),
                             git_engine._STATUS_MAX_BYTES)

    def test_initialization_accepts_preview_id_and_nested_scope_groups(self):
        self.skill(self.a, 'codex', 'grouped', '# Grouped\n')
        self.skill(self.a, 'agents', 'assigned', '# Assigned\n')
        preview = self.a.init_preview()
        result = self.a.init_apply({
            'preview_id': preview['preview_id'], 'repos': self.repos(),
            'plan': {'personal': {'skills': ['grouped']}, 'assignments': {'assigned': 'company'}},
        })
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['preview_id'], preview['preview_id'])
        self.assertEqual(self.remote_skill('personal', 'grouped'), '# Grouped\n')
        self.assertEqual(self.remote_skill('company', 'assigned'), '# Assigned\n')

    def test_conflict_resolution_accepts_both_strategy_spellings(self):
        self.configure(self.a, ('personal',))
        asset = 'skills/fixture'
        backup = self.a.root / 'conflicts' / 'personal' / asset / 'snapshot'
        with patch.object(self.a, 'sync_now', return_value={'ok': True}) as sync_now:
            for strategy in ('remote', 'keep_remote', 'local', 'keep_local'):
                with self.subTest(strategy=strategy):
                    models.save_conflicts({'personal': {asset: {
                        'local_deleted': True, 'backup_path': str(backup),
                    }}}, self.a.data_dir)
                    result = self.a.resolve_conflict('personal', asset, strategy)
                    self.assertTrue(result['ok'], result)
                    self.assertEqual(models.load_conflicts(self.a.data_dir)['personal'], {})
        self.assertEqual(sync_now.call_count, 2)

    def test_antigravity_projection_backs_up_identical_copy_and_reports_divergence_once(self):
        self.initialize(self.a)
        antigravity = self.a.home / '.gemini/config/skills'
        identical = self.skill(self.a, 'antigravity', 'identical', '# Shared\n')
        self.assertEqual(identical.parent, antigravity)
        result = self.a.create_skill('identical', 'personal', '# Shared\n')['sync']
        self.assertTrue(result['ok'], result)
        self.assertEqual(identical.readlink(), self.canonical(self.a, 'personal', 'identical'))
        self.assert_backup(self.a, 'antigravity', 'identical', '# Shared\n')

        divergent = self.skill(self.a, 'antigravity', 'divergent', '# Local change\n')
        result = self.a.create_skill('divergent', 'personal', '# Canonical\n')['sync']
        self.assertTrue(result['ok'], result)
        first, = result['dedup']['divergent_conflicts']
        self.assertTrue(first['displaced'])
        self.assertEqual(result['dedup']['duplicate_count'], 0)
        canonical = self.canonical(self.a, 'personal', 'divergent')
        self.assertEqual(divergent.readlink(), canonical)
        for report in (self.a.dedup_now(), self.a.sync_now()['dedup']):
            self.assertEqual(report['divergent_conflicts'], [])
        self.assertEqual((Path(first['backup_path']) / 'SKILL.md').read_text(), '# Local change\n')
        asset = 'skills/divergent'
        conflict = models.load_conflicts(self.a.data_dir)['personal'][asset]
        self.assertEqual(conflict['kind'], 'divergent_local_displaced')
        self.assertTrue(conflict['displaced'])
        self.assertEqual(conflict['active_source'], str(canonical))
        archive = Path(conflict['backup_path'])
        self.assertTrue(archive.is_relative_to(self.a.root / 'conflicts'))
        self.assertEqual((archive / 'local/skills/divergent/SKILL.md').read_text(), '# Local change\n')
        shutil.rmtree(self.a.root / 'dedup-backups')
        choice = self.a.resolve_conflict('personal', asset, 'local')
        self.assertTrue(choice['sync']['ok'], choice)
        self.assertEqual(self.remote_skill('personal', 'divergent'), '# Local change\n')
        for root in self.a._host_roots().values():
            self.assertEqual((root / 'divergent').readlink(), canonical)
        self.assertNotIn(asset, models.load_conflicts(self.a.data_dir)['personal'])

        divergent.unlink()
        self.skill(self.a, 'antigravity', 'divergent', '# New local variant\n')
        claude = self.a._host_roots()['claude'] / 'divergent'
        claude.unlink()
        self.skill(self.a, 'claude', 'divergent', '# Claude variant\n')
        # The existing HTTP route sends False when the board omits the legacy flag.
        self.assertTrue(self.a.dedup_now(adopt_divergent=False)['ok'])
        conflict = models.load_conflicts(self.a.data_dir)['personal'][asset]
        extra, = conflict['additional_backups']
        self.assertEqual((Path(extra) / 'local/skills/divergent/SKILL.md').read_text(), '# New local variant\n')
        self.assertTrue(self.a.resolve_conflict('personal', asset, 'remote')['ok'])
        self.assertEqual((canonical / 'SKILL.md').read_text(), '# Local change\n')
        self.assertEqual(divergent.readlink(), canonical)
        self.assertEqual(claude.readlink(), canonical)
        self.assertNotIn(asset, models.load_conflicts(self.a.data_dir)['personal'])
        self.assertTrue(Path(extra).is_dir())

    def test_live_duplicate_count_drops_to_zero_after_dedup(self):
        self.initialize(self.a)
        codex = self.skill(self.a, 'codex', 'local-duplicate', '# Same\n')
        antigravity = self.skill(self.a, 'antigravity', 'local-duplicate', '# Same\n')
        state = models.load_state(self.a.data_dir)
        state['dedup'] = {'duplicate_count': 99, 'backup_paths': ['private-backup']}
        state['dedup_scopes'] = ['company']
        models.save_state(state, self.a.data_dir)
        self.assertTrue(self.a.update_config({'repos': {'company': {'enabled': False}}})['ok'])
        before = self.a.get_status()['dedup']
        self.assertEqual(before, {'duplicate_count': 1})
        result = self.a.dedup_now()
        self.assertEqual(result['duplicate_count'], 0)
        after = self.a.get_status()['dedup']
        self.assertEqual(after['duplicate_count'], 0)
        self.assertGreaterEqual(after['cleaned_count'], 1)
        self.assertTrue(codex.is_symlink() or antigravity.is_symlink())
        self.assertEqual(codex.resolve(), antigravity.resolve())

    def test_status_and_assets_count_duplicates_without_hashing_or_holding_lock(self):
        self.skill(self.a, 'codex', 'duplicate', '# Same\n')
        self.skill(self.a, 'antigravity', 'duplicate', '# Same\n')
        scan = scanner.scan_duplicate_skills

        def count(*args, **kwargs):
            self.assertFalse(self.a._lock._is_owned())
            self.assertFalse(kwargs['include_hashes'])
            return scan(*args, **kwargs)

        with patch.object(scanner, 'scan_duplicate_skills', side_effect=count) as scanned, \
                patch.object(scanner, 'normalize_tree_hash', side_effect=AssertionError('unexpected hashing')) as digest:
            self.assertEqual(self.a.get_status()['dedup']['duplicate_count'], 1)
            self.assertEqual(self.a.get_assets()['dedup']['duplicate_count'], 1)
            self.assertEqual(scanned.call_count, 2)
            digest.assert_not_called()

    def test_reads_use_published_snapshot_while_sync_holds_write_lock(self):
        self.initialize(self.a)
        before = self.a.get_status()
        history = self.a.list_history('personal', limit=100)
        peer = CapabilitySyncService(data_dir=self.a.data_dir, home=self.a.home)
        entered = threading.Event()
        release = threading.Event()
        sync_scope = peer._sync_scope
        results = []

        def slow_sync(*args):
            entered.set()
            release.wait(3)
            return sync_scope(*args)

        with patch.object(peer, '_sync_scope', side_effect=slow_sync):
            worker = threading.Thread(target=lambda: results.append(
                peer.sync_now(trigger='test_refresh', run_cli_reconcile=False)))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                started = time.monotonic()
                status = peer.get_status()
                devices = peer.get_devices()
                assets = peer.get_assets()
                running_history = peer.list_history('personal', limit=100)
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertTrue(all(view['ok'] for view in (status, devices, assets)))
                self.assertEqual(status, before)
                self.assertEqual(running_history, history)
                self.assertEqual(assets['inventory'], before['inventory'])
                devices['repos'].clear()
                self.assertEqual(peer.get_status()['repos'], before['repos'])
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertTrue(results[0]['ok'], results)

        # Contend again so the assertion checks publication at write completion.
        with ThreadPoolExecutor(max_workers=1) as reader, peer._lock:
            self.assertEqual(reader.submit(peer.get_status).result(timeout=0.5)['last_trigger'],
                             'test_refresh')

    def test_cold_contended_reads_only_use_persisted_json(self):
        models.save_config({'enabled': True, 'repos': self.repos(('personal',))}, self.a.data_dir)
        models.save_state({'last_trigger': 'persisted', 'repos': {'personal': {
            'visibility': 'available', 'available': True, 'devices': [],
        }}}, self.a.data_dir)
        with patch.object(self.a, '_duplicate_count', side_effect=AssertionError('unexpected scan')), \
                patch.object(self.a, '_repo', side_effect=AssertionError('unexpected repo read')), \
                ThreadPoolExecutor(max_workers=1) as reader, self.a._lock:
            self.assertEqual(reader.submit(self.a.get_status).result(timeout=0.5)['last_trigger'],
                             'persisted')
            self.assertTrue(reader.submit(self.a.get_devices).result(timeout=0.5)['ok'])
            self.assertTrue(reader.submit(self.a.get_assets).result(timeout=0.5)['ok'])
            self.assertEqual(reader.submit(self.a.list_history, 'personal').result(timeout=0.5), [])

    def test_divergent_upstream_sources_converge_on_newest_physical_copy(self):
        self.initialize(self.a)
        older = self.skill(self.a, 'codex', 'lark-fixture', '# Older\n')
        newest = self.skill(self.a, 'antigravity', 'lark-fixture', '# Newest\n')
        os.utime(older / 'SKILL.md', ns=(1, 1))
        os.utime(newest / 'SKILL.md', ns=(2, 2))
        target = self.a.home / 'external-copy'
        target.mkdir()
        (target / 'SKILL.md').write_text('# Another copy\n')
        alias = self.a._host_roots()['claude'] / 'lark-fixture'
        alias.parent.mkdir(parents=True)
        alias.symlink_to(target)
        self.assertEqual(self.a.get_status()['dedup']['duplicate_count'], 1)
        report = self.a.dedup_now()
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['duplicate_count'], 0)
        self.assertEqual(older.readlink(), newest)
        self.assertEqual(alias.readlink(), newest)
        self.assertTrue(all(row['displaced'] for row in report['divergent_conflicts']))
        self.assertEqual({row['host'] for row in report['divergent_conflicts']}, {'codex', 'claude'})

    def test_init_rejects_duplicate_rule_targets_and_directories_before_any_writes(self):
        def rule(relative):
            path = self.a.home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'# {path.name}\n')
            return {'scope': 'personal', 'name': path.name, 'kind': 'rule', 'source_path': str(path)}

        codex = rule('.codex/AGENTS.md')
        claude = rule('.claude/CLAUDE.md')
        cursor = self.a.home / '.cursor/rules'
        cursor.mkdir(parents=True)
        directory = {'scope': 'personal', 'name': 'rules', 'kind': 'rule', 'source_path': str(cursor)}
        for assignments in ([codex, {**claude, 'segment': 'global.md'}], [codex, {**directory, 'segment': 'cursor'}]):
            with self.subTest(assignments=assignments):
                result = self.a.init_apply({'repos': self.repos(), 'assignments': assignments})
                self.assertEqual(result, {'ok': False, 'error': 'invalid_initialization_plan'})
                self.assertFalse(self.a.root.exists())
                for remote in self.remotes.values():
                    refs = subprocess.run(['git', '-C', str(remote), 'for-each-ref'], check=True, capture_output=True)
                    self.assertEqual(refs.stdout, b'')
        dotted = rule('.cursor/.cursorrules')
        result = self.initialize(self.a, assignments=[dotted])
        self.assertEqual(result['imports'][0]['asset'], 'rules/global.md')
        self.assertEqual((self.a.root / 'repos/personal/rules/global.md').read_text(), '# .cursorrules\n')
