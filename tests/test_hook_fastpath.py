"""Isolated standard-library Hook fast paths; never contact installed services."""
from contextlib import ExitStack
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tatai.install import rename_switch

ROOT = Path(__file__).resolve().parents[1]
CLIENTS = ('plugins/session-board/scripts/hook_client.py',
           'plugins/session-board-claude/scripts/claude_hook_client.py')


def load(index, source=None):
    spec = importlib.util.spec_from_file_location('fastpath_' + str(index), ROOT / CLIENTS[index])
    module = importlib.util.module_from_spec(spec)
    if source is None:
        spec.loader.exec_module(module)
    else:
        exec(compile(source, CLIENTS[index], 'exec'), module.__dict__)
    return module


class HookFastpathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        (self.data / 'token').write_text('test-token')
        root = self.data / 'runtime/releases/test'
        root.mkdir(parents=True)
        (self.data / 'runtime-location.json').write_text(json.dumps({'root': str(root)}))
        self.root = root.resolve()

    def invoke(self, index, payload=None, replies=None, error=None, env=None, argv=None, module=None):
        module = module or load(index)
        payload = payload or {'hook_event_name': 'SessionStart', 'transcript_path': '/test'}
        response = Mock(status=200)
        response.read.side_effect = [json.dumps(v).encode() for v in (replies or [{'output': {'reason': '中文'}}])]
        client = Mock()
        client.getresponse.return_value = response
        if error:
            client.request.side_effect = error
        out = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
        err = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
        child = Mock(returncode=0)
        child.communicate.return_value = (b'{"reason":"fallback"}', b'')
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env or {}, clear=True))
            stack.enter_context(patch.object(module, 'DATA', self.data))
            stack.enter_context(patch.object(module.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))))
            stack.enter_context(patch.object(module.sys, 'stdout', out))
            stack.enter_context(patch.object(module.sys, 'stderr', err))
            stack.enter_context(patch.object(module.sys, 'argv', argv or ['client']))
            stack.enter_context(patch.object(module.os, 'getppid', return_value=123))
            connection = stack.enter_context(patch.object(module.http.client, 'HTTPConnection', return_value=client))
            run = stack.enter_context(patch.object(module.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout=b'{"reason":"fallback"}', stderr=b'')))
            popen = stack.enter_context(patch.object(module.subprocess, 'Popen', return_value=child))
            if index:
                stack.enter_context(patch.object(module.signal, 'signal'))
                stack.enter_context(patch.object(module.time, 'sleep'))
            result = module.main()
            out.flush()
            output = out.buffer.getvalue()
        return SimpleNamespace(result=result, output=output, client=client, connection=connection, run=run, popen=popen)

    def test_online_zero_subprocess_and_output(self):
        for index in range(2):
            with self.subTest(index=index):
                r = self.invoke(index)
                self.assertEqual(r.result, 0)
                self.assertEqual(json.loads(r.output), {'reason': '中文'})
                r.run.assert_not_called()
                r.popen.assert_not_called()
                r.client.close.assert_called_once()
                path, = r.client.request.call_args.args[1:]
                self.assertEqual(path, '/internal/claude-hooks' if index else '/internal/board-hooks')
                self.assertEqual(r.client.request.call_args.kwargs['headers']['X-Board-Token'], 'test-token')

    def test_codex_filter_skips_all_work(self):
        cases = [{'hook_event_name': 'PostToolUse'}, {'thread_source': 'subagent'},
                 {'source': {'subagent': 'worker'}}, {'ephemeral': True}, {'transcript_path': ''}]
        for fields in cases:
            r = self.invoke(0, {'hook_event_name': 'Stop', **fields})
            r.connection.assert_not_called()
            r.run.assert_not_called()
        for index in range(2):
            for name in ('TOWER_IGNORE_SESSION', 'SESSION_BOARD_IGNORE'):
                r = self.invoke(index, env={name: '1'})
                r.connection.assert_not_called()
                r.run.assert_not_called()
                r.popen.assert_not_called()
        (self.data / 'service-disabled.json').write_text('{}')
        for index in range(2):
            r = self.invoke(index)
            r.connection.assert_not_called()
            r.run.assert_not_called()
            r.popen.assert_not_called()

    def test_codex_timeouts_and_port(self):
        for event, timeout in [('PreInvocation', 8), ('UserPromptSubmit', 8), ('Stop', 5), ('PreToolUse', 5), ('SessionStart', 4)]:
            r = self.invoke(0, {'hook_event_name': event}, env={'BOARD_PORT': '12345'})
            r.connection.assert_called_once_with('127.0.0.1', 12345, timeout=timeout)

    def test_runner_identity_matches_runtime(self):
        for index, runtime in [(0, 'hook.py'), (1, 'claude_hook.py')]:
            namespace = {'os': os, '_identity': None}
            source = (ROOT / 'scripts' / runtime).read_text()
            identity = 'def _enrich_runner_identity(payload):' + source.split('def _enrich_runner_identity(payload):')[1].split('\n\ndef main():')[0]
            exec(identity, namespace)
            for prefix in ('SESSION_BOARD_', 'TOWER_', 'TATAI_'):
                for provider in ('codex', 'claude', ''):
                    env = {prefix + 'CLI_RUNNER': '1', prefix + 'ROOT_SESSION': 'root', prefix + 'CLI_PROVIDER': provider}
                    for payload in ({}, {'cli_runner': False, 'root_session_id': 'explicit', 'cliRunner': False, 'rootSessionId': 'explicit'}):
                        with patch.dict(os.environ, env, clear=True), patch.object(os, 'getppid', return_value=123):
                            expected, actual = dict(payload), dict(payload)
                            namespace['_enrich_runner_identity'](expected)
                            load(index)._enrich_runner_identity(actual)
                            self.assertEqual(actual, expected)

    def test_claude_ticket_wait_in_process(self):
        r = self.invoke(1, replies=[{'wait': {'ticket': 'a'}}, {'ticket': 'b', 'done': False}, {'done': True, 'output': {'decision': 'block'}}])
        self.assertEqual(json.loads(r.output), {'decision': 'block'})
        self.assertEqual([c.args[1] for c in r.client.request.call_args_list], ['/internal/claude-hooks', '/internal/claude-hooks/wait', '/internal/claude-hooks/wait'])
        self.assertEqual(json.loads(r.client.request.call_args_list[-1].kwargs['body']), {'ticket': 'b'})
        r.popen.assert_not_called()
        r.run.assert_not_called()

    def test_claude_wait_parent_and_deadline(self):
        m = load(1)
        with patch.object(m.os, 'getppid', return_value=124), patch.object(m, 'post') as post:
            self.assertIsNone(m.wait_for('a', 'token', 123, {}, self.data))
            post.assert_not_called()
        with patch.object(m.time, 'monotonic', side_effect=[0, 0, 4000]), patch.object(m, 'post') as post:
            self.assertIsNone(m.wait_for('a', 'token', 123, {}, self.data))
            post.assert_not_called()

    def test_offline_and_missing_token_use_runtime(self):
        for index in range(2):
            r = self.invoke(index, error=ConnectionRefusedError())
            fallback = r.popen if index else r.run
            fallback.assert_called_once()
            self.assertEqual(fallback.call_args.args[0], [load(index).sys.executable, '-B', str(self.root / 'scripts' / ('claude_hook.py' if index else 'hook.py'))])
        (self.data / 'token').unlink()
        for index in range(2):
            r = self.invoke(index)
            (r.popen if index else r.run).assert_called_once()
            r.connection.assert_not_called()

    def test_claude_rewake_and_question_keep_runtime(self):
        for payload, argv in [({'hook_event_name': 'Stop'}, ['client', '--rewake']), ({'hook_event_name': 'PreToolUse', 'tool_name': 'AskUserQuestion'}, ['client'])]:
            r = self.invoke(1, payload, argv=argv)
            r.connection.assert_not_called()
            r.popen.assert_called_once()
            if '--rewake' in argv:
                self.assertEqual(r.popen.call_args.args[0][-1], '--rewake')

    def test_http_rejection_no_fallback(self):
        for index in range(2):
            m = load(index)
            for status in (400, 403):
                with patch.object(m, 'post', return_value=(status, {})):
                    r = self.invoke(index, module=m)
                r.run.assert_not_called()
                r.popen.assert_not_called()
                self.assertEqual(r.result, 0)

    def test_successful_registration_wait_failure_never_registers_twice(self):
        m = load(1)
        with patch.object(m, 'wait_for', side_effect=RuntimeError('broken wait')):
            r = self.invoke(1, replies=[{'wait': {'ticket': 'a'}}], module=m)
        r.popen.assert_not_called()
        self.assertEqual(r.client.request.call_count, 1)

    def test_timeout_fallback_and_data_override(self):
        for index in range(2):
            r = self.invoke(index, error=TimeoutError(), env={'BOARD_DATA_DIR': str(self.data)})
            (r.popen if index else r.run).assert_called_once()

    def test_claude_lost_ticket_replays_in_process(self):
        r = self.invoke(1, {'hook_event_name': 'PermissionRequest'}, replies=[
            {'wait': {'ticket': 'a'}}, {'lost': True}, {'wait': {'ticket': 'b'}},
            {'done': True, 'output': {'decision': 'allow'}},
        ])
        self.assertEqual(json.loads(r.output), {'decision': 'allow'})
        self.assertEqual(json.loads(r.client.request.call_args_list[1].kwargs['body']),
                         {'ticket': 'a', 'replay': True})
        r.popen.assert_not_called()

    def test_tower_rewrite_roundtrip_and_online(self):
        for index, rel in enumerate(CLIENTS):
            source = (ROOT / rel).read_text()
            rewritten = rename_switch._rewrite_plugin_client_text(source, 'tower')
            self.assertNotIn('.codex/session-board-ui', rewritten)
            self.assertNotIn('BOARD_DATA_DIR', rewritten)
            self.assertEqual(rename_switch._rewrite_plugin_client_text(rewritten, 'legacy', from_spec=rename_switch.IDENTITY_PROFILES['tower']), source)
            m = load(index, rewritten)
            r = self.invoke(index, env={'TOWER_DATA_DIR': str(self.data), 'TOWER_PORT': '12345'}, module=m)
            r.run.assert_not_called()
            r.popen.assert_not_called()
            self.assertEqual(json.loads(r.output), {'reason': '中文'})
            r.connection.assert_called_once_with('127.0.0.1', 12345, timeout=5 if index else 4)


class InstalledHookRefreshTests(unittest.TestCase):
    def test_installed_caches_refresh_atomically_and_idempotently(self):
        from tatai import identity
        from tatai.install import app_installer
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, data, plugins = root / 'home', root / 'data', root / 'sources'
            home.mkdir()
            data.mkdir()
            caches = []
            for host, name, market, script in (
                    ('codex', identity.CODEX_PLUGIN, identity.CODEX_MARKETPLACE, 'hook_client.py'),
                    ('claude', identity.CLAUDE_PLUGIN, identity.CLAUDE_MARKETPLACE, 'claude_hook_client.py')):
                source = plugins / name
                shutil.copytree(ROOT / 'plugins' / name, source)
                cache = home / ('.' + host) / 'plugins/cache' / market / name / '1.0.0'
                shutil.copytree(source, cache)
                (cache / 'scripts' / script).write_text('old nested Python hook')
                caches.append((source, cache, script))
            result = app_installer.sync_registered_host_plugins(data, plugins_root=plugins, home=home)
            for host in ('codex', 'claude'):
                self.assertEqual(result[host], {'ok': True, 'synced': True})
            for source, cache, script in caches:
                self.assertEqual((cache / 'scripts' / script).read_bytes(), (source / 'scripts' / script).read_bytes())
                self.assertEqual((cache / 'scripts' / script).stat().st_mode & 0o777,
                                 0o700 if (source / 'scripts' / script).stat().st_mode & 0o111 else 0o600)
            self.assertTrue((home / 'plugins' / identity.CODEX_PLUGIN).is_symlink())
            result = app_installer.sync_registered_host_plugins(data, plugins_root=plugins, home=home)
            self.assertTrue(all(not result[h]['synced'] and result[h]['ok'] for h in ('codex', 'claude')))
            self.assertFalse(list(home.rglob('.staging-*')))

    def test_uninstalled_skips_and_redirected_cache_is_never_written(self):
        from tatai import identity
        from tatai.install import app_installer
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, data = root / 'home', root / 'data'
            home.mkdir()
            data.mkdir()
            result = app_installer.sync_registered_host_plugins(data, plugins_root=ROOT / 'plugins', home=home)
            self.assertEqual(result, {})
            self.assertEqual(list(home.iterdir()), [])
            outside = root / 'unrelated'
            outside.mkdir()
            (outside / 'marker').write_text('untouched')
            (home / '.codex/plugins').mkdir(parents=True)
            (home / '.codex/plugins/cache').symlink_to(outside)
            result = app_installer.sync_registered_host_plugins(data, plugins_root=ROOT / 'plugins', home=home)
            self.assertFalse(result['codex']['ok'])
            self.assertEqual(list(outside.iterdir()), [outside / 'marker'])

    def test_atomic_exchange_failure_keeps_old_cache_and_returns_diagnostic(self):
        from tatai import identity
        from tatai.install import app_installer
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, data = root / 'home', root / 'data'
            home.mkdir()
            data.mkdir()
            cache = home / '.codex/plugins/cache' / identity.CODEX_MARKETPLACE / identity.CODEX_PLUGIN / '1.0.0'
            shutil.copytree(ROOT / 'plugins' / identity.CODEX_PLUGIN, cache)
            script = cache / 'scripts/hook_client.py'
            script.write_text('old hook')
            with patch.object(app_installer, '_exchange_plugin_directories', side_effect=OSError('exchange failed')):
                result = app_installer.sync_registered_host_plugins(data, plugins_root=ROOT / 'plugins', home=home)
            self.assertFalse(result['codex']['ok'])
            self.assertEqual(script.read_text(), 'old hook')
            self.assertFalse(list(home.rglob('.staging-*')))


if __name__ == '__main__':
    unittest.main()
