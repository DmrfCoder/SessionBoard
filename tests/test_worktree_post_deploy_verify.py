"""Project default verification: explicit precedence, snapshot and HTTP contracts."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai import paths
from tatai.core import worktree_guard as guard, worktree_integrator as integration
from tests.test_worktree_core import GitWorktreeFixture
from tatai.storage.stores import WorktreeStore
from tatai.web.handlers import worktree as handlers


class ProjectPostDeployVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = str(Path(self.tmp.name).resolve())
        self.store = WorktreeStore(Path(self.root) / 'data')
        self.steps = [dict(id='health', mode='research', brief='检查服务版本')]
        self.store.set_repo_post_deploy_verify(self.root, True, self.steps)
        self.board = SimpleNamespace(worktree_store=self.store, lock=threading.RLock(), sessions={})

    def parse(self, block=''):
        return guard.parse_worktree_deploy_handoff(
            '<tower-deploy-after-merge>部署预发' + block + '</tower-deploy-after-merge>')

    def snapshot(self, request):
        return integration.snapshot_post_deploy_verify(request, self.store, self.root)

    def test_four_states_and_explicit_precedence(self):
        absent = self.parse()
        self.assertFalse(absent['post_verify_declared'])
        default = self.snapshot(absent)
        self.assertEqual(default['post_verify_source'], 'project_default')
        self.assertEqual(default['post_verify'][0]['permission_mode'], 'read_only')
        self.assertEqual(default['post_verify'][0]['verify'], 'none')
        explicit = self.parse('<tower-post-deploy-verify>' + json.dumps([
            dict(id='explicit', mode='review', brief='检查页面')]) + '</tower-post-deploy-verify>')
        self.assertTrue(explicit['post_verify_declared'])
        self.assertFalse(explicit['explicit_disabled'])
        self.assertEqual(self.snapshot(explicit)['post_verify'][0]['id'], 'explicit')
        disabled = self.parse('<tower-post-deploy-verify disabled="true" />')
        self.assertEqual(disabled['rejected_reason'], '')
        self.assertTrue(disabled['explicit_disabled'])
        self.assertFalse(disabled['post_verify_auto_close'])
        self.assertEqual(self.snapshot(disabled)['post_verify_source'], 'explicit_disabled')
        self.assertEqual(self.snapshot(disabled)['post_verify'], [])
        invalid = self.parse('<tower-post-deploy-verify>bad json</tower-post-deploy-verify>')
        self.assertEqual(invalid['rejected_reason'], 'invalid_post_verify')
        self.assertTrue(invalid['post_verify_declared'])
        with self.assertRaises(ValueError):
            self.snapshot(invalid)

    def test_disable_payloads_and_malformed_declarations(self):
        for payload in ('none', 'off', '[]', ''):
            with self.subTest(payload=payload):
                parsed = self.parse('<tower-post-deploy-verify disabled="yes">' + payload
                                    + '</tower-post-deploy-verify>')
                self.assertTrue(parsed['explicit_disabled'])
                self.assertEqual(parsed['rejected_reason'], '')
        for block in ('<tower-post-deploy-verify />',
                      '<tower-post-deploy-verify disabled="maybe" />',
                      '<tower-post-deploy-verify disabled="true" disabled="true" />',
                      '<tower-post-deploy-verify other="true" />',
                      '<tower-post-deploy-verify disabled="true">[{}]</tower-post-deploy-verify>',
                      '<tower-post-deploy-verify>[]</tower-post-deploy-verify>',
                      '<tower-post-deploy-verify>off</tower-post-deploy-verify>',
                      '<tower-post-deploy-verify disabled="true" />' * 2):
            with self.subTest(block=block):
                parsed = self.parse(block)
                self.assertEqual(parsed['rejected_reason'], 'invalid_post_verify')
                with self.assertRaises(ValueError):
                    self.snapshot(parsed)

    def test_snapshot_is_stable_and_continuation_respected(self):
        request = self.snapshot(dict(continue_after_deploy=True))
        self.assertFalse(request['post_verify_auto_close'])
        self.store.set_repo_post_deploy_verify(self.root, False, [])
        self.assertEqual(self.snapshot(request), request)
        no_chain = self.snapshot({})
        self.assertEqual(no_chain['post_verify_source'], 'none')
        self.store.set_repo_post_deploy_verify(self.root, True, self.steps)
        self.assertEqual(self.snapshot(no_chain), no_chain)

    def source(self, request=None, implicit=False):
        record = dict(session_id='record', meta={}, branch_name='branch', host='codex', repo_root=self.root)
        return integration._source(self.board, record, handoff={'request': request or {}}, implicit=implicit)

    def test_source_and_callback_transport_default_snapshot(self):
        source = self.source()
        self.assertEqual(source['post_verify_source'], 'project_default')
        self.assertEqual(integration._callback_mode(source['request']), 'continue')
        callback = dict(batch_id='b', batch_seq=1, batch_state='settled', mode='continue', state='pending')
        pending = integration._callback_delivery(dict(session_id='record'), 'sid', callback, source['handoff'])
        self.assertEqual(pending['post_verify'], source['post_verify'])
        self.assertTrue(pending['post_verify_auto_close'])
        self.assertEqual(pending['post_verify_source'], 'project_default')

    def test_implicit_skips_default_and_invalid_explicit_never_falls_back(self):
        source = self.source(dict(post_verify=self.steps), implicit=True)
        self.assertEqual(source['post_verify'], [])
        self.assertEqual(source['post_verify_source'], 'implicit_skipped')
        self.assertEqual(integration._callback_mode(source['request']), 'report')
        with self.assertRaises(ValueError):
            self.source(self.parse('<tower-post-deploy-verify>bad</tower-post-deploy-verify>'))
        with self.assertRaises(ValueError):
            self.snapshot(dict(post_verify_declared=True, post_verify=[]))

    def test_corrupt_default_is_rejected(self):
        with patch.object(self.store, 'get_repo_post_deploy_verify', return_value=dict(
                enabled=True, steps=[dict(mode='ops', brief='执行安装')])):
            with self.assertRaisesRegex(ValueError, '副作用'):
                self.snapshot({})

    def http(self, payload=None):
        return SimpleNamespace(server=self.board, path='/api/worktrees/post-deploy-verify?' + urlencode(
            dict(repo_root=self.root)), read_browser_json=Mock(return_value=payload), send_json=Mock())

    def test_http_read_write_and_permission_normalization(self):
        handler = self.http(dict(repo_root=self.root, enabled=True, steps=[
            dict(mode='review', brief='检查版本', permission_mode='turbo')]))
        with patch.object(handlers.worktree, 'resolve_repo_root', return_value=self.root):
            handlers.post_post_deploy_verify(handler, '', None)
            code, body = handler.send_json.call_args.args
            self.assertEqual(code, 200)
            self.assertTrue(body['enabled'])
            self.assertGreater(body['updated_at'], 0)
            self.assertEqual(body['steps'][0]['permission_mode'], 'read_only')
            reader = self.http()
            handlers.get_post_deploy_verify(reader, '', None)
            self.assertEqual(reader.send_json.call_args.args, (code, body))

    def test_http_rejects_side_effects_bad_steps_and_bad_enabled(self):
        cases = [dict(enabled=True, steps=[dict(mode=mode, brief='操作')]) for mode in ('ops', 'code')]
        cases += [dict(enabled='true', steps=[]), dict(enabled=True, steps='bad'),
                  dict(enabled=True, steps=[dict(mode='review', brief='检查', depends_on=['missing'])]),
                  dict(enabled=True, steps=[] ,unknown=True)]
        before = self.store.get_repo_post_deploy_verify(self.root)
        with patch.object(handlers.worktree, 'resolve_repo_root', return_value=self.root):
            for payload in cases:
                handler = self.http(dict(repo_root=self.root, **payload))
                handlers.post_post_deploy_verify(handler, '', None)
                code, body = handler.send_json.call_args.args
                self.assertEqual(code, 400)
                self.assertTrue(body['error'])
                self.assertEqual(self.store.get_repo_post_deploy_verify(self.root), before)
        reader = self.http()
        reader.path = '/api/worktrees/post-deploy-verify'
        handlers.get_post_deploy_verify(reader, '', None)
        self.assertEqual(reader.send_json.call_args.args[0], 400)


class ProjectVerifyHandoffPersistenceTests(GitWorktreeFixture):
    SID = '964d4244-848a-4ca8-8b95-81851ef8c738'

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.store.set_settings({'auto_commit_main_after_deploy': False, 'sync_remote_before_deploy': False})
        _, checkout = self.create(self.SID)
        self.board = SimpleNamespace(
            worktree_store=self.store, lock=threading.RLock(),
            sessions={self.SID: {'session_id': self.SID, 'status': 'completed',
                                'provider': 'codex', 'cwd': str(checkout)}},
            followups={}, pending_cli_followups={}, bump_event_seq=Mock(), record_followup_request=Mock())
        handlers.arm_worktree_auto_merge(self.board, self.SID, record=self.record(), prompt='修复预发问题')
        self.root = self.record()['repo_root']
        self.store.set_repo_post_deploy_verify(self.root, True, [dict(mode='research', brief='检查服务')])

    def record(self):
        return self.store.get_worktree(self.SID)

    def record_handoff(self, block=''):
        parsed = guard.parse_worktree_deploy_handoff(
            '<tower-deploy-after-merge>部署预发' + block + '</tower-deploy-after-merge>')
        return handlers._record_agent_deploy_handoff(
            self.board, self.SID, self.store, self.record(), {}, parsed=parsed)

    def test_project_default_frozen_in_deferred_request(self):
        self.record_handoff()
        request = self.record()['meta']['deferred_deploy']
        self.assertEqual(request['post_verify_source'], 'project_default')
        self.store.set_repo_post_deploy_verify(self.root, False, [])
        self.record_handoff()
        self.assertEqual(self.record()['meta']['deferred_deploy']['post_verify'], request['post_verify'])
        source = integration._source(self.board, self.record(), handoff={'request': request})
        self.assertEqual(source['post_verify'], request['post_verify'])
        self.assertTrue(source['post_verify_auto_close'])

    def test_explicit_disable_clears_previously_snapshotted_chain(self):
        self.record_handoff()
        self.record_handoff('<tower-post-deploy-verify disabled="true" />')
        request = self.record()['meta']['deferred_deploy']
        self.assertEqual(request['post_verify'], [])
        self.assertTrue(request['explicit_disabled'])
        self.assertEqual(request['post_verify_source'], 'explicit_disabled')
        source = integration._source(self.board, self.record(), handoff={'request': request})
        self.assertEqual(integration._callback_mode(source['request']), 'report')

    def test_invalid_explicit_is_rejected_without_a_default_request(self):
        self.record_handoff('<tower-post-deploy-verify>bad</tower-post-deploy-verify>')
        meta = self.record()['meta']
        self.assertEqual(meta['deploy_handoff_warning']['reason'], 'invalid_post_verify')
        self.assertFalse((meta.get('deferred_deploy') or {}).get('post_verify'))


if __name__ == '__main__':
    unittest.main()
