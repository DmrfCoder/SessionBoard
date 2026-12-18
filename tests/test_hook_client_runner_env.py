"""All Hook clients reject foreign process identity and label inherited fields."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_client(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLIENTS = (
    ('codex', load_client('runner_codex_hook', 'scripts/hook.py')),
    ('claude', load_client('runner_claude_hook', 'scripts/claude_hook.py')),
    ('antigravity', load_client('runner_agy_hook', 'scripts/antigravity_hook.py')),
    ('antigravity', load_client('runner_agy_plugin', 'plugins/session-board-antigravity/scripts/antigravity_hook_client.py')),
)


class RunnerEnvironmentTests(unittest.TestCase):
    def enrich(self, client, env, payload=None):
        value = dict(payload or {})
        with patch.dict(os.environ, env, clear=True), patch.object(client.os, 'getppid', return_value=4321):
            client._enrich_runner_identity(value)
        return value

    def fields(self, host):
        return ('cli_runner', 'root_session_id', 'cli_runner_env', 'hook_ppid', 'cli_provider') if host == 'codex' else (
            'cliRunner', 'rootSessionId', 'cliRunnerEnv', 'hookPpid', 'cliProvider')

    def test_foreign_provider_rejected_for_all_clients_and_brands(self):
        for host, client in CLIENTS:
            for prefix in ('TOWER_', 'TATAI_', 'SESSION_BOARD_'):
                for foreign in {'codex', 'claude', 'antigravity'} - {host}:
                    with self.subTest(client=client.__name__, prefix=prefix, foreign=foreign):
                        self.assertEqual(self.enrich(client, {
                            prefix + 'CLI_RUNNER': '1', prefix + 'ROOT_SESSION': 'foreign-root',
                            prefix + 'AGY_LAUNCH_ID': 'foreign-launch', prefix + 'CLI_PROVIDER': foreign,
                        }), {})

    def test_legacy_codex_leak_rejected_by_non_codex_clients(self):
        for host, client in CLIENTS:
            if host == 'codex':
                continue
            for prefix in ('TOWER_', 'TATAI_', 'SESSION_BOARD_'):
                with self.subTest(client=client.__name__, prefix=prefix):
                    self.assertEqual(self.enrich(client, {
                        prefix + 'CLI_RUNNER': '1', prefix + 'ROOT_SESSION': 'old-codex',
                        prefix + 'AGY_LAUNCH_ID': 'old-launch', 'CODEX_THREAD_ID': 'old-codex',
                    }), {})

    def test_same_host_identity_and_provenance_all_brands(self):
        for host, client in CLIENTS:
            runner, root, provenance, ppid, provider = self.fields(host)
            for prefix in ('TOWER_', 'TATAI_', 'SESSION_BOARD_'):
                with self.subTest(client=client.__name__, prefix=prefix):
                    value = self.enrich(client, {
                        prefix + 'CLI_RUNNER': '1', prefix + 'ROOT_SESSION': 'root',
                        prefix + 'AGY_LAUNCH_ID': 'launch', prefix + 'CLI_PROVIDER': ' ' + host.upper() + ' ',
                    })
                    expected = {runner: True, root: 'root', provenance: True, ppid: 4321, provider: host}
                    if host == 'antigravity':
                        expected['launchId'] = 'launch'
                    self.assertEqual(value, expected)

    def test_explicit_input_not_overwritten_or_marked_as_inherited(self):
        for host, client in CLIENTS:
            runner, root, provenance, ppid, provider = self.fields(host)
            explicit = {runner: False, root: '', provider: 'explicit'}
            if host == 'antigravity':
                explicit['launchId'] = ''
            with self.subTest(client=client.__name__):
                value = self.enrich(client, {
                    'SESSION_BOARD_CLI_RUNNER': '1', 'SESSION_BOARD_ROOT_SESSION': 'environment',
                    'SESSION_BOARD_AGY_LAUNCH_ID': 'environment', 'SESSION_BOARD_CLI_PROVIDER': host,
                }, explicit)
                self.assertEqual(value, explicit)
                self.assertNotIn(provenance, value)
                self.assertNotIn(ppid, value)

    def test_partial_explicit_input_only_marks_fields_actually_inherited(self):
        for host, client in CLIENTS:
            runner, root, provenance, ppid, provider = self.fields(host)
            with self.subTest(client=client.__name__):
                value = self.enrich(client, {'TOWER_CLI_RUNNER': '1', 'TOWER_ROOT_SESSION': 'env',
                                            'TOWER_CLI_PROVIDER': host}, {runner: False})
                self.assertFalse(value[runner])
                self.assertEqual(value[root], 'env')
                self.assertTrue(value[provenance])
                self.assertEqual(value[ppid], 4321)

    def test_provider_fallback_and_no_identity_no_provenance(self):
        for host, client in CLIENTS:
            runner, root, provenance, ppid, provider = self.fields(host)
            with self.subTest(client=client.__name__):
                value = self.enrich(client, {'SESSION_BOARD_ROOT_SESSION': 'root', 'TATAI_CLI_PROVIDER': host})
                self.assertEqual(value[root], 'root')
                self.assertEqual(value[provider], host)
                self.assertTrue(value[provenance])
                self.assertEqual(self.enrich(client, {'TOWER_CLI_PROVIDER': host}), {})

    def test_current_brand_priority_and_no_cross_prefix_identity_mixing(self):
        for host, client in CLIENTS:
            with self.subTest(client=client.__name__):
                value = self.enrich(client, {
                    'SESSION_BOARD_ROOT_SESSION': 'current', 'SESSION_BOARD_CLI_PROVIDER': host,
                    'TOWER_CLI_RUNNER': '1', 'TOWER_ROOT_SESSION': 'other', 'TOWER_CLI_PROVIDER': 'foreign',
                })
                self.assertEqual(value[self.fields(host)[1]], 'current')
                self.assertNotIn(self.fields(host)[0], value)

    def test_current_identity_brand_priority_and_missing_provider_constant(self):
        for host, client in CLIENTS:
            if not hasattr(client, '_identity'):
                continue
            for identity in (SimpleNamespace(ENV_CLI_RUNNER='TATAI_CLI_RUNNER'),
                             SimpleNamespace(ENV_CLI_RUNNER='TATAI_CLI_RUNNER', ENV_CLI_PROVIDER='TATAI_CLI_PROVIDER')):
                with self.subTest(client=client.__name__, identity=identity), patch.object(client, '_identity', identity):
                    value = self.enrich(client, {'TATAI_ROOT_SESSION': 'current', 'TATAI_CLI_PROVIDER': host,
                                                'TOWER_ROOT_SESSION': 'other', 'TOWER_CLI_PROVIDER': 'foreign'})
                    self.assertEqual(value[self.fields(host)[1]], 'current')

    def test_foreign_environment_does_not_strip_explicit_http_input(self):
        for host, client in CLIENTS:
            runner, root, provenance, ppid, provider = self.fields(host)
            explicit = {runner: True, root: 'explicit', provider: host}
            with self.subTest(client=client.__name__):
                self.assertEqual(self.enrich(client, {'TOWER_CLI_RUNNER': '1', 'TOWER_ROOT_SESSION': 'foreign',
                                                     'TOWER_CLI_PROVIDER': 'unrelated'}, explicit), explicit)

    def test_legacy_same_host_without_provider_still_supported(self):
        for host, client in CLIENTS:
            runner, root, provenance, ppid, provider = self.fields(host)
            with self.subTest(client=client.__name__):
                value = self.enrich(client, {'SESSION_BOARD_CLI_RUNNER': '1', 'SESSION_BOARD_ROOT_SESSION': 'root',
                                            'SESSION_BOARD_AGY_LAUNCH_ID': 'launch'})
                self.assertTrue(value[runner])
                self.assertTrue(value[provenance])
                self.assertNotIn(provider, value)


if __name__ == '__main__':
    unittest.main()
