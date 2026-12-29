"""Isolated contract, security, durability and projection tests for Tower Todo sink."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from tatai import paths
from tatai.core.todo_sink import client, config, evaluator, filters, schema
from tatai.core.todo_sink.service import TodoSinkService
from tatai.core.todo_sink.store import TodoSinkStore
from tatai.storage import schema as db_schema
from tatai.storage.db import open_db
from tatai.storage.conn_pool import close_pooled_connections
from tatai.storage.wal_keeper import close_wal_keeper


def event(seq=1, sid='session-1', kind='upsert', **overrides):
    fields = dict(node='devbox', session_id=sid, event_seq=seq, event_id=f'{sid}-{seq}-{kind}',
                  occurred_at=123, ui_base_url='http://127.0.0.1:19001', title='Review release',
                  summary='', project_name='tower')
    fields.update(overrides)
    if kind == 'close':
        fields.setdefault('trigger_reason', 'user_replied')
        return schema.build_close_event(close_reason='User replied', **fields)
    fields.setdefault('trigger_reason', 'waiting_confirmation')
    return schema.build_upsert_event(tier='action_now', next_action='Approve MR', **fields)


MR_URL = 'https://code.byted.org/team/project/merge_requests/42'
SETTINGS_URL = 'https://settings.bytedance.net/deploy/123'
LIBRA_URL = 'https://data.bytedance.net/libra/flight/6120665/edit'


def watch_event(anchor='libra:6120665', seq=2, **changes):
    fields = dict(node='devbox', session_id='session-1', event_seq=seq,
                  event_id=f'watch-{seq}', occurred_at=123, title='Observe object',
                  ui_base_url='http://localhost:19001', trigger_reason='external_watch',
                  tier='watching', primary_anchor=anchor, entity_anchors=[anchor],
                  watch_condition='Next workday inspect platform status')
    if anchor.startswith('mr:'):
        fields['mr_urls'] = [MR_URL]
    if anchor.startswith('settings_deploy:'):
        fields['settings_deploy_urls'] = [SETTINGS_URL]
    fields.update(changes)
    return schema.build_upsert_event(**fields)


def fact_event(seq=3, **changes):
    fields = dict(node='devbox', session_id='session-1', event_seq=seq,
                  event_id=f'fact-{seq}', occurred_at=123, title='Completed repair',
                  summary='Fixed the notification issue')
    fields.update(changes)
    return schema.build_fact_event(**fields)


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='tower-todo-unit-')
        self.root = Path(self.temp.name)
        self.data = self.root / 'board'
        self.home = self.root / 'home'
        self.home.mkdir()
        self.env = patch.dict(os.environ, {'HOME': str(self.home), 'BOARD_DATA_DIR': str(self.data),
                                          config.CONFIG_ENV_VAR: str(self.root / 'missing.json'),
                                          config.PRIVACY_BLACKLIST_ENV_VAR: str(self.root / 'blacklist.json')})
        self.env.start()
        self.paths_patch = patch.object(paths, 'DATA_DIR', self.data)
        self.paths_patch.start()

    def tearDown(self):
        close_pooled_connections()
        close_wal_keeper(self.data)
        self.paths_patch.stop()
        self.env.stop()
        self.temp.cleanup()
        log = os.environ.get('TATAI_TEST_GUARD_LOG')
        if log:
            self.assertEqual(Path(log).read_text(), '', 'Isolation guard must remain empty')

    def private(self, name, content, mode=0o600):
        path = self.root / name
        path.write_text(content, encoding='utf-8')
        path.chmod(mode)
        return path


class ConfigTests(IsolatedCase):
    def settings(self, **changes):
        token = self.private('token', 'unit-only-ingest-secret')
        data = dict(enabled=True, node='devbox', token_path=str(token))
        data.update(changes)
        return self.private('config.json', json.dumps(data))

    def test_missing_disabled_and_environment_override(self):
        self.assertFalse(config.load_sink_config().enabled)
        path = self.settings(enabled=False)
        self.assertFalse(config.load_sink_config(path).enabled)
        path = self.settings()
        with patch.dict(os.environ, {config.CONFIG_ENV_VAR: str(path)}):
            self.assertTrue(config.load_sink_config().enabled)

    def test_config_cache_refreshes_file_dependencies_and_does_not_share_mutable_rules(self):
        path = self.settings(excluded_topics=['private'])
        with patch.object(config, '_read_private_file', wraps=config._read_private_file) as read:
            first = config.load_sink_config(path)
            first.privacy_blacklist['excluded_topics'].append('local change')
            count = read.call_count
            self.assertEqual(config.load_sink_config(path).privacy_blacklist, {'excluded_topics': ['private']})
            self.assertEqual(read.call_count, count)
            path = self.settings(node='mac')
            self.assertEqual(config.load_sink_config(path).node, 'mac')
            blacklist = self.private('override.json', '{"excluded_topics":["new"]}')
            env = {config.PRIVACY_BLACKLIST_ENV_VAR: str(blacklist)}
            self.assertEqual(config.load_sink_config(path, env=env).privacy_blacklist, {'excluded_topics': ['new']})
            blacklist.chmod(0o644)
            self.assertEqual(config.load_sink_config(path, env=env).privacy_blacklist, {})
            (self.root / 'token').chmod(0o644)
            self.assertFalse(config.load_sink_config(path, env=env).enabled)

    def test_missing_config_only_stats_without_opening(self):
        with patch.object(config, '_read_private_file') as read:
            self.assertEqual(config.load_sink_config().disabled_reason, 'config_missing')
            self.assertEqual(config.load_sink_config().disabled_reason, 'config_missing')
        read.assert_not_called()

    def test_default_endpoints(self):
        for node, expected in [('mac', 'http://10.37.62.124:8787/api/focus/tower/events'),
                               ('devbox', 'http://127.0.0.1:8787/api/focus/tower/events')]:
            with self.subTest(node=node):
                loaded = config.load_sink_config(self.settings(node=node))
                self.assertTrue(loaded.enabled)
                self.assertEqual(loaded.endpoint, expected)

    def test_missing_empty_and_control_character_tokens_disable(self):
        for content in ('', 'abc\nsecret', 'abc\x00secret', 'abc\tsecret'):
            with self.subTest(content=repr(content)):
                path = self.settings()
                (self.root / 'token').write_text(content)
                self.assertFalse(config.load_sink_config(path).enabled)
        path = self.settings(token_path=str(self.root / 'absent'))
        self.assertFalse(config.load_sink_config(path).enabled)

    def test_private_file_permissions_and_symlinks(self):
        for name in ('config.json', 'token'):
            for mode in (0o644, 0o660):
                with self.subTest(name=name, mode=mode):
                    path = self.settings()
                    (self.root / name).chmod(mode)
                    self.assertFalse(config.load_sink_config(path).enabled)
            path = self.settings()
            original = self.root / name
            target = self.root / (name + '.target')
            original.rename(target)
            original.symlink_to(target)
            self.assertFalse(config.load_sink_config(path).enabled)
            original.unlink()
        self.assertTrue(config.load_sink_config(self.settings()).enabled)

    def test_wrong_owner_and_nonregular_files_are_rejected(self):
        path = self.settings()
        with patch.object(config.os, 'getuid', return_value=os.getuid() + 1):
            self.assertFalse(config.load_sink_config(path).enabled)
        fifo = self.root / 'fifo'
        os.mkfifo(fifo, 0o600)
        self.assertEqual(config.load_ingest_token(fifo)[0], None)

    def test_unsafe_urls_disable_without_io(self):
        for url in ('javascript:alert(1)', 'file:///tmp/data', 'ftp://localhost/file',
                    'https://user:password@localhost/', 'http://localhost/\r\nX:yes',
                    'http://localhost/%0d%0a', 'http://localhost:0/'):
            with self.subTest(url=url):
                self.assertFalse(config.validate_http_url(url))
                self.assertFalse(config.load_sink_config(self.settings(endpoint=url)).enabled)
                self.assertFalse(config.load_sink_config(self.settings(ui_base_url=url)).enabled)

    def test_secret_scrubbing(self):
        secret = 'unit-only-ingest-secret'
        scrubbed = config.scrub_secret_text(f'error {secret}\nX-Focus-Ingest-Token: {secret}\nagain {secret}', secret)
        self.assertNotIn(secret, scrubbed)
        self.assertNotIn('X-Focus-Ingest-Token', scrubbed)
        self.assertEqual(config.scrub_secret_text('unknown transport secret'), '[REDACTED]')

    def _write_remote_settings(self, directory, payload):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / 'remote-settings.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def test_plan_a_remote_ui_base_url_resolution_priority_and_normalization(self):
        mac_dir = self.home / 'Library' / 'Application Support' / 'Tower'
        devbox_dir = self.home / '.tower-devbox'
        board_dir = self.root / 'env-board'
        explicit_data_dir = self.root / 'arg-board'

        self._write_remote_settings(devbox_dir, {
            'enabled': True, 'relay_url': 'wss://jofun.net/tower/v1/agent',
            'custom_slug': 'xuefanggang-devbox', 'access_pin': 'pin-secret-1234',
        })
        env_base = {'HOME': str(self.home)}
        for raw_ui in (None, '', 'http://127.0.0.1:50544', 'http://localhost:50544', 'http://[::1]:50544'):
            cfg_path = self.settings() if raw_ui is None else self.settings(ui_base_url=raw_ui)
            with self.subTest(raw_ui=raw_ui):
                loaded = config.load_sink_config(cfg_path, env=env_base)
                self.assertTrue(loaded.enabled)
                self.assertEqual(loaded.ui_base_url, 'https://jofun.net/tower/xuefanggang-devbox')

        # macOS Tower path takes precedence over Linux devbox path
        self._write_remote_settings(mac_dir, {
            'enabled': True, 'relay_url': 'https://jofun.net/tower/',
            'custom_slug': 'xuefanggang', 'access_pin': 'pin-mac-9999',
        })
        cfg_path = self.settings()
        loaded = config.load_sink_config(cfg_path, env=env_base)
        self.assertEqual(loaded.ui_base_url, 'https://jofun.net/tower/xuefanggang')

        # BOARD_DATA_DIR takes precedence over macOS Tower path
        self._write_remote_settings(board_dir, {
            'enabled': True, 'relay_url': 'ws://relay.example.test/tower/v1/agent/',
            'custom_slug': 'env-slug',
        })
        loaded = config.load_sink_config(cfg_path, env={**env_base, 'BOARD_DATA_DIR': str(board_dir)})
        self.assertEqual(loaded.ui_base_url, 'http://relay.example.test/tower/env-slug')

        # Explicit data_dir takes highest precedence
        self._write_remote_settings(explicit_data_dir, {
            'enabled': True, 'relay_url': 'https://jofun.net/tower',
            'custom_slug': 'data-dir-slug',
        })
        loaded = config.load_sink_config(
            cfg_path, env={**env_base, 'BOARD_DATA_DIR': str(board_dir)}, data_dir=explicit_data_dir,
        )
        self.assertEqual(loaded.ui_base_url, 'https://jofun.net/tower/data-dir-slug')

        # Explicit non-loopback ui_base_url is preserved and not overridden
        explicit_cfg = self.settings(ui_base_url='https://custom.example.test/tower/')
        loaded = config.load_sink_config(explicit_cfg, env=env_base, data_dir=explicit_data_dir)
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.ui_base_url, 'https://custom.example.test/tower')

        # Invalid non-empty ui_base_url still fails with invalid_ui_base_url
        for bad_url in ('ftp://jofun.net/tower', 'http://127.0.0.1:50544/?q=1', 'http://127.0.0.1:50544/#frag'):
            with self.subTest(bad_url=bad_url):
                loaded = config.load_sink_config(self.settings(ui_base_url=bad_url), env=env_base, data_dir=explicit_data_dir)
                self.assertFalse(loaded.enabled)
                self.assertEqual(loaded.disabled_reason, 'invalid_ui_base_url')

        # Disabled or absent remote-settings falls back to local default port
        empty_home = self.root / 'empty-home'
        empty_home.mkdir()
        disabled_dir = self.root / 'disabled-remote'
        self._write_remote_settings(disabled_dir, {
            'enabled': False, 'relay_url': 'https://jofun.net/tower', 'custom_slug': 'xuefanggang',
        })
        loaded = config.load_sink_config(self.settings(), env={'HOME': str(empty_home)}, data_dir=disabled_dir, default_port=51234)
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.ui_base_url, 'http://127.0.0.1:51234')

    def test_remote_settings_cache_invalidation_symlink_and_pin_isolation(self):
        remote_dir = self.root / 'cache-remote'
        empty_home = self.root / 'cache-home'
        empty_home.mkdir()
        env = {'HOME': str(empty_home)}
        cfg_path = self.settings()
        pin = 'super-secret-access-pin-987654'

        remote_file = self._write_remote_settings(remote_dir, {
            'enabled': True, 'relay_url': 'https://jofun.net/tower',
            'custom_slug': 'first-slug', 'access_pin': pin,
        })
        first = config.load_sink_config(cfg_path, env=env, data_dir=remote_dir)
        self.assertEqual(first.ui_base_url, 'https://jofun.net/tower/first-slug')
        self.assertNotIn(pin, repr(first))
        self.assertNotIn(pin, json.dumps(first.__dict__))

        # Modify slug -> cache invalidates immediately
        self._write_remote_settings(remote_dir, {
            'enabled': True, 'relay_url': 'https://jofun.net/tower',
            'custom_slug': 'second-slug', 'access_pin': pin,
        })
        second = config.load_sink_config(cfg_path, env=env, data_dir=remote_dir)
        self.assertEqual(second.ui_base_url, 'https://jofun.net/tower/second-slug')

        # Disable remote settings -> falls back immediately
        self._write_remote_settings(remote_dir, {
            'enabled': False, 'relay_url': 'https://jofun.net/tower',
            'custom_slug': 'second-slug', 'access_pin': pin,
        })
        disabled = config.load_sink_config(cfg_path, env=env, data_dir=remote_dir, default_port=50544)
        self.assertEqual(disabled.ui_base_url, 'http://127.0.0.1:50544')

        # Re-enable then delete -> falls back immediately
        self._write_remote_settings(remote_dir, {
            'enabled': True, 'relay_url': 'https://jofun.net/tower',
            'custom_slug': 'third-slug', 'access_pin': pin,
        })
        self.assertEqual(config.load_sink_config(cfg_path, env=env, data_dir=remote_dir).ui_base_url,
                         'https://jofun.net/tower/third-slug')
        remote_file.unlink()
        self.assertEqual(config.load_sink_config(cfg_path, env=env, data_dir=remote_dir, default_port=50544).ui_base_url,
                         'http://127.0.0.1:50544')

        # Symlinked remote-settings.json is rejected and pin never leaks
        target = self.root / 'remote-target.json'
        target.write_text(json.dumps({
            'enabled': True, 'relay_url': 'https://jofun.net/tower',
            'custom_slug': 'symlink-slug', 'access_pin': pin,
        }), encoding='utf-8')
        remote_file.symlink_to(target)
        symlink_loaded = config.load_sink_config(cfg_path, env=env, data_dir=remote_dir, default_port=50544)
        self.assertTrue(symlink_loaded.enabled)
        self.assertEqual(symlink_loaded.ui_base_url, 'http://127.0.0.1:50544')
        self.assertNotIn(pin, repr(symlink_loaded))


class SchemaTests(IsolatedCase):
    def test_l4_bool_compatibility_and_self_meta_rejection(self):
        for base in (event(), fact_event(), event(kind='close')):
            with self.subTest(kind=base['event_type']):
                with self.assertRaises(ValueError):
                    schema.validate_event(dict(base, is_l4=True))
                for bad in (1, None, 'true'):
                    with self.assertRaises(ValueError):
                        schema.validate_event(dict(base, is_l4=bad))
                with self.assertRaises(ValueError):
                    schema.validate_event(dict(base, is_self_meta=True))
        closed = schema.build_sanitized_excluded_close_event(node='devbox', session_id='s', event_seq=1,
                                                            ui_base_url='http://localhost:19001', is_l4=True)
        self.assertTrue(schema.validate_event(closed)['is_l4'])
        self.assertEqual((closed['title'], closed['project_name'], closed['close_reason']),
                         ('Excluded session', 'excluded', 'Session excluded from Todo sync'))

    def test_libra_draft_tiers_and_object_specific_restrictions(self):
        draft = watch_event(tier='action_now', next_action='前往 Libra 提审启动')
        self.assertNotIn('watch_condition', draft)
        watching = watch_event()
        self.assertNotIn('next_action', watching)
        for valid, missing, forbidden in ((draft, 'next_action', 'watch_condition'),
                                          (watching, 'watch_condition', 'next_action')):
            for change in ({missing: ''}, {forbidden: 'unexpected'}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    schema.validate_event(dict(valid, **change))
            invalid = dict(valid)
            invalid.pop(missing)
            with self.assertRaises(ValueError):
                schema.validate_event(invalid)
        for anchor in ('mr:42', 'settings_deploy:123'):
            with self.subTest(anchor=anchor), self.assertRaises(ValueError):
                watch_event(anchor, tier='action_now', next_action='Review')

    def test_external_watch_admission_matrix(self):
        for anchor in ('libra:6120665', 'mr:42', 'settings_deploy:123'):
            built = watch_event(anchor)
            self.assertEqual(schema.parse_watch_primary_anchor(built['canonical_key']), anchor)
            self.assertEqual(schema.validate_event(built), built)
        for anchor, field, wrong in [('mr:42', 'mr_urls', MR_URL.replace('/42', '/43')),
                                     ('settings_deploy:123', 'settings_deploy_urls', SETTINGS_URL.replace('123', '124'))]:
            for values in ([], [wrong]):
                with self.subTest(anchor=anchor, values=values), self.assertRaises(ValueError):
                    watch_event(anchor, **{field: values})
        for changes in ({'primary_anchor': 'topic:x'}, {'primary_anchor': 'libra:x'},
                        {'watch_condition': ''},
                        {'entity_anchors': []}, {'canonical_key': 'tower:devbox:session-1'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                watch_event(**changes)
        with self.assertRaises(ValueError):
            event(canonical_key='tower_watch:libra:6120665')

    def test_settings_urls_and_url_anchors(self):
        self.assertEqual(schema.extract_settings_deploy_urls(SETTINGS_URL), [SETTINGS_URL])
        for url in ('javascript:alert(1)', 'https://settings.bytedance.net',
                    'https://user@settings.bytedance.net/deploy/123', SETTINGS_URL + '#x',
                    'https://settings.bytedance.net.evil.com/deploy/123', MR_URL, LIBRA_URL):
            with self.subTest(url=url):
                self.assertEqual(schema.extract_settings_deploy_urls(url), [])
                with self.assertRaises(ValueError):
                    schema.validate_event(dict(fact_event(), settings_deploy_urls=[url]))
        self.assertEqual(schema.extract_entity_anchors(LIBRA_URL, MR_URL, SETTINGS_URL),
                         ['libra:6120665', 'mr:42', 'settings_deploy:123'])

    def test_fact_limits_optional_fields_and_forbidden_details(self):
        built = fact_event(title='x' * 151, summary='x' * 401,
                           artifacts=['a' * 121] + [f'log{i}.txt' for i in range(25)])
        self.assertEqual(len(built['title']), 150)
        self.assertEqual(len(built['summary']), 400)
        self.assertEqual(len(built['artifacts']), 20)
        self.assertEqual(len(built['artifacts'][0]), 120)
        minimal = fact_event()
        for field in ('project_name', 'source_url', 'artifacts'):
            self.assertNotIn(field, minimal)
        invalid = [{'title': ''}, {'summary': ''}, {'title': 'x' * 151}, {'summary': 'x' * 401},
                   {'artifacts': ['x'] * 21}, {'artifacts': ['x' * 121]},
                   {'is_self_meta': True}, {'tier': 'watching'}, {'next_action': 'Review'},
                   {'watch_condition': 'Tomorrow'}, {'close_reason': 'Done'}]
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(ValueError):
                schema.validate_event(dict(minimal, **change))

    def test_artifact_extraction_security_and_technical_tokens(self):
        arts = schema.extract_artifacts('日志 /Users/u/Downloads/1223_honor.txt 版本 3.9.49-rc.1.1-bugfix '
            '分支 dev_v3.9.49 /service/settings/v3 `missing_shared_tag` `1128` `【抖音推送】测试` '
            '`>= 41.0.0` 192.0.2.10 config.yaml settings.yml build.gradle Cargo.toml '
            '/code/Push_Android2/private.java /code/Push_Android_L3）/safe.kt token=fixture-only-value secret=fixturesecret password=fixturepassword cookie=fixturecookie Bearer fixturebearer')
        for value in ('1223_honor.txt', '3.9.49-rc.1.1-bugfix', 'dev_v3.9.49',
                      '/service/settings/v3', 'missing_shared_tag', 'config.yaml', 'safe.kt'):
            self.assertIn(value, arts)
        for value in ('1128', '192.0.2.10', 'private.java'):
            self.assertNotIn(value, arts)
        self.assertFalse(any('/Users/' in a or '抖音' in a or any(word in a.lower() for word in
                             ('token', 'secret', 'password', 'cookie', 'bearer')) for a in arts))

    def test_object_redacted_close_and_mixed_batch_boundaries(self):
        closed = schema.build_sanitized_excluded_close_event(node='devbox', session_id='session-1',
            event_seq=4, canonical_key='tower_watch:libra:6120665', ui_base_url='http://localhost:19001')
        for field in ('topic_id', 'entity_anchors', 'mr_urls', 'settings_deploy_urls', 'uggt_urls', 'session_status', 'artifacts'):
            self.assertNotIn(field, closed)
            with self.assertRaises(ValueError):
                schema.validate_event(dict(closed, **{field: 'running' if field == 'session_status' else []}))
        mixed = [event(), watch_event(), fact_event(), closed]
        self.assertEqual(len(schema.build_request_payload('devbox', mixed)['events']), 4)
        many = [fact_event(seq=i + 1, session_id=f's{i}') for i in range(51)]
        self.assertEqual([len(b) for b in schema.split_event_batches('devbox', many)], [50, 1])
        for batch in schema.split_event_batches('devbox', many):
            self.assertLessEqual(len(client.encode_json(schema.build_request_payload('devbox', batch))), 256 * 1024)
        overhead = len(client.encode_json(schema.build_request_payload('devbox', mixed)))
        exact = [dict(mixed[0], project_name=mixed[0]['project_name'] +
                      'x' * (schema.MAX_REQUEST_BYTES - overhead)), *mixed[1:]]
        self.assertEqual(len(client.encode_json(schema.build_request_payload('devbox', exact))), 256 * 1024)
        with self.assertRaises(ValueError):
            schema.build_request_payload('devbox', [dict(exact[0], project_name=exact[0]['project_name'] + 'x'), *exact[1:]])

    def test_all_fifteen_trigger_reasons_and_wrong_group(self):
        self.assertEqual(len(schema.TRIGGER_REASONS), 15)
        self.assertEqual(schema.VALID_EVENT_TYPES, {'upsert', 'close', 'fact'})
        self.assertEqual(schema.FACT_TRIGGER_REASONS, {'session_completed_fact', 'session_progress_fact'})
        for trigger in schema.TRIGGER_REASONS:
            if trigger == 'external_watch':
                valid = watch_event()
            elif trigger in schema.FACT_TRIGGER_REASONS:
                valid = fact_event(trigger_reason=trigger)
            elif trigger == 'l4_or_excluded':
                valid = schema.build_sanitized_excluded_close_event(node='devbox', session_id='s',
                    event_seq=1, ui_base_url='http://localhost:19001')
            else:
                valid = event(kind='upsert' if trigger in schema.UPSERT_TRIGGER_REASONS else 'close',
                              trigger_reason=trigger)
            self.assertEqual(schema.validate_event(valid)['trigger_reason'], trigger)
            for kind in schema.VALID_EVENT_TYPES - {valid['event_type']}:
                with self.subTest(trigger=trigger, kind=kind), self.assertRaises(ValueError):
                    schema.validate_event(dict(valid, event_type=kind))
        with self.assertRaises(ValueError):
            event(trigger_reason='invented')

    def test_build_source_url_task_fallback_and_remote_slug(self):
        uid = '12345678-1234-5678-1234-567812345678'
        self.assertEqual(
            schema.build_source_url('https://jofun.net/tower/xuefanggang/', uid),
            f'https://jofun.net/tower/xuefanggang/tasks/{uid}',
        )
        self.assertEqual(
            schema.build_source_url('https://jofun.net/tower/xuefanggang', 'custom/session 1'),
            'https://jofun.net/tower/xuefanggang/?task=custom%2Fsession%201',
        )
        self.assertEqual(
            schema.build_source_url('http://127.0.0.1:19001', 'session-1'),
            'http://127.0.0.1:19001/?task=session-1',
        )
        self.assertEqual(
            schema.build_source_url('https://jofun.net/tower/xuefanggang', uid, sanitized=True),
            'https://jofun.net/tower/xuefanggang/',
        )

    def test_uggt_url_and_anchor_extraction_dedup_and_validation(self):
        tid1 = 'agt_0123456789abcdef'
        tid2 = 'agt_fedcba98765432100123456789abcdef'
        https_url = f'https://uggt.bytedance.net/workbench?task={tid1}'
        http_url = f'http://uggt.bytedance.net/workbench?task={tid2}'
        # Explicit URL + bare ID of same task ID -> deduped, preferring explicit URL regardless of order
        self.assertEqual(schema.extract_uggt_urls(f'单号 {tid1} 报告 {https_url}'), [https_url])
        self.assertEqual(schema.extract_uggt_urls(f'报告 {https_url} 单号 {tid1}'), [https_url])
        # Bare 16-32 hex ID auto-completes to http://uggt.bytedance.net/workbench?task=<id>
        self.assertEqual(schema.extract_uggt_urls(f'知微分析 {tid2} 已产出'), [http_url])
        self.assertEqual(
            schema.extract_entity_anchors(f'uggt:{tid1} {https_url} {tid2}'),
            [f'uggt:{tid1}', f'uggt:{tid2}'],
        )
        # Reject fake domains, wrong paths, multiple task params, credential queries, fragments, userinfo
        bad_urls = (
            f'https://uggt.bytedance.net.evil.com/workbench?task={tid1}',
            f'https://uggt.bytedance.net/other?task={tid1}',
            f'https://uggt.bytedance.net/workbench?task={tid1}&task={tid2}',
            f'https://uggt.bytedance.net/workbench?task={tid1}&token=secret123',
            f'https://uggt.bytedance.net/workbench?task={tid1}#frag',
            f'https://user@uggt.bytedance.net/workbench?task={tid1}',
        )
        for bad in bad_urls:
            with self.subTest(bad=bad):
                self.assertEqual(schema.extract_uggt_urls(bad), [])
                self.assertEqual(schema.extract_entity_anchors(bad), [])
                with self.assertRaises(ValueError):
                    schema.validate_event(dict(fact_event(), uggt_urls=[bad]))

    def test_progress_fact_uggt_urls_session_status_and_redacted_close(self):
        uggt_url = 'https://uggt.bytedance.net/workbench?task=agt_0123456789abcdef'
        for status in ('running', 'waiting_confirmation', 'watching', 'completed', 'idle'):
            with self.subTest(status=status):
                built = fact_event(
                    trigger_reason='session_progress_fact',
                    session_status=status,
                    uggt_urls=[uggt_url, uggt_url],
                    entity_anchors=['uggt:agt_0123456789abcdef'],
                )
                self.assertEqual(built['trigger_reason'], 'session_progress_fact')
                self.assertEqual(built['session_status'], status)
                self.assertEqual(built['uggt_urls'], [uggt_url])
        for bad_status in ('', 'paused', 'done', 123):
            with self.subTest(bad_status=bad_status), self.assertRaises(ValueError):
                schema.validate_event(dict(fact_event(trigger_reason='session_progress_fact'), session_status=bad_status))
        closed = schema.build_sanitized_excluded_close_event(
            node='devbox', session_id='s', event_seq=1, ui_base_url='https://jofun.net/tower/xuefanggang',
        )
        for forbidden, value in (('uggt_urls', [uggt_url]), ('session_status', 'running')):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                schema.validate_event(dict(closed, **{forbidden: value}))

    def test_text_limits_normalized_builders_and_strict_validator(self):
        built = event(title='x' * 151, summary='中' * 401)
        self.assertEqual(len(built['title']), 150)
        self.assertEqual(len(built['summary']), 400)
        base = dict(node='devbox', session_id='s', event_seq=1, ui_base_url='http://localhost:19001')
        for tier, field in [('action_now', 'next_action'), ('watching', 'watch_condition')]:
            built = schema.build_upsert_event(tier=tier, trigger_reason='session_followup', **{field: '中' * 301}, **base)
            self.assertEqual(len(built[field]), 300)
        closed = schema.build_close_event(close_reason='x' * 201, trigger_reason='user_replied', **base)
        self.assertEqual(len(closed['close_reason']), 200)
        self.assertEqual(event(title=' a\n  b\t c ')['title'], 'a b c')
        for field, limit in [('title', 150), ('summary', 400), ('next_action', 300),
                             ('watch_condition', 300), ('close_reason', 200)]:
            candidate = dict(closed if field == 'close_reason' else event(), **{field: 'x' * (limit + 1)})
            with self.subTest(field=field), self.assertRaises(ValueError):
                schema.validate_event(candidate)

    def test_required_details_identity_and_schema_version(self):
        for candidate, field in [(event(), 'next_action'), (event(kind='close'), 'close_reason')]:
            for invalid in ('', None):
                with self.assertRaises(ValueError):
                    schema.validate_event(dict(candidate, **{field: invalid}))
        watching = dict(event(), tier='watching')
        with self.assertRaises(ValueError):
            schema.validate_event(watching)
        for changes in ({'canonical_key': 'wrong'}, {'event_seq': 0}, {'event_seq': True},
                        {'event_id': ''}, {'node': 'other'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                schema.validate_event(dict(event(), **changes))
        payload = schema.build_request_payload('devbox', [event()])
        self.assertEqual(payload['schema_version'], 1)
        self.assertEqual(payload['events'][0]['canonical_key'], 'tower:devbox:session-1')

    def test_anchor_mr_extraction_and_deduplication(self):
        url = 'https://code.byted.org/team/project/merge_requests/42'
        self.assertEqual(schema.extract_entity_anchors('libra:123 mr:42 meego:abc topic:work libra:123', topic_id='work'),
                         ['libra:123', 'mr:42', 'meego:abc', 'topic:work'])
        self.assertEqual(schema.extract_mr_urls(f'{url} {url} https://example.org/team/project/merge_requests/42'), [url])
        built = event(entity_anchors=['mr:42', 'mr:42'], mr_urls=[url, url])
        self.assertEqual(built['entity_anchors'], ['mr:42'])
        self.assertEqual(built['mr_urls'], [url])
        for field, values in [('entity_anchors', ['bad:42']), ('mr_urls', ['https://code.byted.org/42'])]:
            with self.assertRaises(ValueError):
                schema.validate_event(dict(event(), **{field: values}))

    def test_count_and_utf8_byte_batch_boundaries(self):
        events = [event(sid=f's-{i}') for i in range(51)]
        self.assertEqual([len(b) for b in schema.split_event_batches('devbox', events)], [50, 1])
        for invalid in ([], events, [events[0], events[0]]):
            with self.assertRaises(ValueError):
                schema.build_request_payload('devbox', invalid)
        one = event(project_name='')
        overhead = len(client.encode_json(schema.build_request_payload('devbox', [one])))
        exact = dict(one, project_name='中' * ((schema.MAX_REQUEST_BYTES - overhead) // 3)
                     + 'x' * ((schema.MAX_REQUEST_BYTES - overhead) % 3))
        self.assertEqual(len(client.encode_json(schema.build_request_payload('devbox', [exact]))), 256 * 1024)
        with self.assertRaises(ValueError):
            schema.build_request_payload('devbox', [dict(exact, project_name=exact['project_name'] + 'x')])
        with self.assertRaises(ValueError):
            schema.split_event_batches('devbox', [dict(exact, project_name=exact['project_name'] + 'x')])
        large = [event(sid=f'large-{i}', project_name='中' * 30000) for i in range(5)]
        batches = schema.split_event_batches('devbox', large)
        self.assertGreater(len(batches), 1)
        self.assertEqual([e for b in batches for e in b], large)
        for batch in batches:
            self.assertLessEqual(len(client.encode_json(schema.build_request_payload('devbox', batch))), 256 * 1024)

    def test_sanitized_close_contains_no_sensitive_metadata(self):
        closed = schema.build_sanitized_excluded_close_event(node='devbox', session_id='s', event_seq=1,
                    ui_base_url='http://localhost:19001/tower', is_l4=True, is_self_meta=True)
        self.assertEqual(closed['source_url'], 'http://localhost:19001/tower/')
        self.assertEqual(closed['title'], 'Excluded session')
        self.assertEqual(closed['summary'], '')
        self.assertEqual(closed['project_name'], 'excluded')
        for key in ('topic_id', 'entity_anchors', 'mr_urls'):
            self.assertNotIn(key, closed)
            with self.assertRaises(ValueError):
                schema.validate_event(dict(closed, **{key: []}))
        for changes in ({'title': 'private title'}, {'summary': 'private summary'},
                        {'project_name': 'private project'}, {'source_url': 'http://localhost/?secret=x'}):
            with self.assertRaises(ValueError):
                schema.validate_event(dict(closed, **changes))
        with self.assertRaises(ValueError):
            schema.build_sanitized_excluded_close_event(node='devbox', session_id='s', event_seq=1,
                                                        ui_base_url='http://localhost/?secret=x')


class FilterTests(IsolatedCase):
    def test_libra_landed_draft_positive_matrix(self):
        samples = ['已经给新实验 `6120665` 加上了过滤条件并回读核验生效，目前仍保持未启动/待提审状态（未切线上流量）',
                   '已创建实验6120665，待提交审批', '已复制实验6120665，仅创建草稿',
                   '已配置保存实验6120665，待启动', '已将实验6120665更新保存，未启动',
                   '已为实验6120665修改配置，待开启']
        for text in samples:
            with self.subTest(text=text):
                items = filters.classify_external_watches({}, assistant_text=text)
                self.assertEqual(len(items), 1)
                item = items[0]
                for key, value in dict(tier='action_now', primary_anchor='libra:6120665',
                        canonical_key='tower_watch:libra:6120665', title='实验 6120665 待提审启动',
                        next_action='前往 Libra 核对配置并提审启动实验 6120665').items():
                    self.assertEqual(item[key], value)
                self.assertTrue(item['summary'])
                self.assertNotIn('watch_condition', item)
        watching = filters.classify_external_watches({}, assistant_text='实验6120665已启动，建议观察7天')
        self.assertEqual(watching[0]['tier'], 'watching')
        self.assertTrue(watching[0]['watch_condition'])
        self.assertNotIn('next_action', watching[0])

    def test_libra_draft_negative_and_order_independent_priority(self):
        invalid = ['已创建实验1234，待提审', '已创建实验12345678901，未启动',
                   '实验6120665未启动', '已创建实验6120665。未启动待提审']
        for word in ('建议', '可以考虑', '计划', '打算', '准备', '如果', '假设', '需要我', '是否', '要不要'):
            invalid.append(word + '已创建实验6120665，未启动')
        invalid.append('已创建实验6120665，未启动吗？')
        for text in invalid:
            with self.subTest(text=text):
                self.assertEqual(filters.classify_external_watches({}, assistant_text=text), [])
        for terminal in ('已结束', '已下线', '已推全', '已关闭', '已废弃', '老实验',
                         '历史实验', '已排除', '未创建', '创建失败'):
            for before in (False, True):
                pieces = ['已创建实验6120665，待提审', '实验6120665' + terminal]
                if before:
                    pieces.reverse()
                with self.subTest(terminal=terminal, before=before):
                    self.assertEqual(filters.classify_external_watches({}, assistant_text='。'.join(pieces)), [])
        for before in (False, True):
            pieces = ['实验6120665已启动', '已更新实验6120665，未启动待提审']
            if before:
                pieces.reverse()
            items = filters.classify_external_watches({}, assistant_text='。'.join(pieces))
            self.assertEqual([v['tier'] for v in items], ['action_now'])

    def test_external_watch_positive_locality_and_markdown(self):
        positives = [('已启动实验 6120665，等待数据', 'libra:6120665'),
                     (f'已创建 [MR 42]({MR_URL})，等待评审', 'mr:42'),
                     (f'已提交 [Settings 发布单 123]({SETTINGS_URL})，等待灰度', 'settings_deploy:123'),
                     ('已启动实验 6120665。后续建议关注指标', 'libra:6120665'),
                     (f'已启动实验 6120665，MR 42 已搁置 {MR_URL}', 'libra:6120665')]
        for text, anchor in positives:
            with self.subTest(text=text):
                items = filters.classify_external_watches({}, assistant_text=text)
                self.assertEqual([v['primary_anchor'] for v in items], [anchor])
                self.assertTrue(items[0]['watch_condition'])

    def test_external_watch_negative_and_real_draft_wording(self):
        texts = ['建议启动实验 6120665', '计划启动实验 6120665', '假设启动实验 6120665',
                 f'已提供 MR 42 分析 {MR_URL}', '实验 6120665 已结束',
                 f'MR 42 已合入 {MR_URL}', f'Settings 发布单123已全量 {SETTINGS_URL}',
                 '实验6120665未启动，待提审']
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(filters.classify_external_watches({}, assistant_text=text), [])
        self.assertEqual(filters.classify_external_watches({}, assistant_text='已启动实验6120665',
                                                         user_text='什么是实验'), [])
        self.assertEqual(filters.classify_external_watches({'is_l4': True}, assistant_text='已启动实验6120665'), [])

    def test_completion_fact_evidence_and_negative_matrix(self):
        for text in ('已定位日志根因', '已完成修复', '已推送远程分支', '已升级 SDK 到3.9.49', '已完成核验报告',
                     '已完成修复并推送分支（尚未创建 MR），建议关注 CI'):
            with self.subTest(text=text):
                self.assertIsNotNone(filters.classify_completion_fact({}, assistant_text=text))
        result = filters.classify_completion_fact({}, assistant_text='已完成 SDK 升级到 3.9.49-rc.1.1-bugfix 并推送远端',
            recent_user_texts=['请分析 /Users/u/Downloads/1223_honor.txt'])
        self.assertIn('1223_honor.txt', result['artifacts'])
        self.assertIn('3.9.49-rc.1.1-bugfix', result['artifacts'])
        for text in ('纯问答', '纯方案讨论', '尚未完成修复', '修复失败', '请用户确认修复操作'):
            with self.subTest(text=text):
                self.assertIsNone(filters.classify_completion_fact({}, assistant_text=text))
        for ctx in ({'privacy_excluded': True},
                    {'cwd': '/code/PersonalAI'}):
            self.assertIsNone(filters.classify_completion_fact(ctx, assistant_text='已完成修复'))
        self.assertIsNone(filters.classify_completion_fact({}, assistant_text='已完成修复', user_text='什么是修复'))

    def test_l4_and_non_l3_push_metadata_excluded(self):
        contexts = [{'is_l4': True}, {'security_level': 'L4'}, {'archive_level': 'l4'},
                    {'cwd': '/cdProjects/L4/app'}, {'repo_name': 'CoreApp_L4'}]
        contexts += [{'cwd': '/code/' + name} for name in
                     ('Push_Android', 'Push_Android2', 'Push_Android3', 'Push_Android3_fix')]
        for ctx in contexts:
            with self.subTest(ctx=ctx):
                result = filters.evaluate_exclusion(ctx)
                self.assertTrue(result.excluded)
                self.assertTrue(result.is_l4)
                self.assertIsNone(filters.classify_completion_fact(ctx, assistant_text='已完成修复'))
                self.assertEqual(filters.classify_external_watches(ctx, assistant_text='已启动实验6120665'), [])
        for ctx in ({'topic_meta': {'title': '飞书 L4 治理讨论'}}, {'cwd': '/code/Push_Android_L3'}):
            self.assertFalse(filters.evaluate_exclusion(ctx).excluded)
            self.assertIsNotNone(filters.classify_completion_fact(ctx, assistant_text='已完成修复'))

    def test_evidence_redacts_restricted_paths_credentials_home_and_ip(self):
        text = '/code/Push_Android2/private.java /Users/u/Downloads/log.txt 192.0.2.10 '
        text += 'token=fixturetoken secret=fixturesecret password=fixturepassword cookie=fixturecookie Bearer fixturebearer'
        safe = filters._safe_completion_evidence(text)
        self.assertNotIn('Push_Android2', safe)
        self.assertNotIn('/cdProjects/L4', filters._safe_completion_evidence('/cdProjects/L4/app/a.py'))
        self.assertFalse(schema._safe_artifact('/cdProjects/L4/app/a.py'))
        self.assertFalse(schema._safe_artifact('/code/Push_Android2/a.py'))
        for value in ('/Users/u/', '192.0.2.10', 'fixturetoken', 'fixturesecret',
                      'fixturepassword', 'fixturecookie', 'fixturebearer'):
            self.assertNotIn(value, safe)

    def test_minimal_exclusions_block_classifiers_while_bridge_and_workspace_pass(self):
        for ctx in ({'privacy_excluded': True}, {'knowledge_excluded': True}, {'cwd': '/code/PersonalAI'}):
            with self.subTest(blocked=ctx):
                self.assertEqual(filters.classify_external_watches(ctx, assistant_text='已启动实验6120665'), [])
                self.assertIsNone(filters.classify_completion_fact(ctx, assistant_text='已完成修复'))
                self.assertIsNone(filters.classify_progress_fact(ctx, session_status='running', assistant_text='正在排查通知问题'))
        for ctx in ({'source_kind': 'feishu_group'}, {'source_kind': 'feishu_dm'}, {'source_kind': 'manual'},
                    {'workspace_kind': 'tower_agent_workspace'}, {'cwd': '/tmp/tower_agent_workspace/s'}):
            with self.subTest(allowed=ctx):
                self.assertFalse(filters.evaluate_exclusion(ctx).excluded)
                self.assertEqual(len(filters.classify_external_watches(ctx, assistant_text='已启动实验6120665')), 1)
                self.assertIsNotNone(filters.classify_completion_fact(ctx, assistant_text='已完成修复'))
                self.assertIsNotNone(filters.classify_progress_fact(ctx, session_status='running', assistant_text='正在排查通知问题'))
        self.assertTrue(filters.evaluate_exclusion({'session_id': 's'},
                        blacklist={'excluded_session_ids': ['s']}).excluded)

    def test_blacklist_dimensions_and_knowledge_flags(self):
        cases = [('excluded_paths', '/private/work', {'cwd': '/private/work/child'}),
                 ('excluded_projects', 'secret', {'project_name': 'SECRET'}),
                 ('excluded_topics', 'private', {'topic_id': 'private-topic'}),
                 ('excluded_session_ids', 's', {'session_id': 's'})]
        for key, rule, ctx in cases:
            self.assertTrue(filters.evaluate_exclusion(ctx, blacklist={key: [rule]}).excluded)
        self.assertFalse(filters.evaluate_exclusion({'cwd': '/private/work-other'},
                          blacklist={'excluded_paths': ['/private/work']}).excluded)
        for flag in ('privacy_excluded', 'knowledge_excluded', 'exclude_from_todo'):
            self.assertTrue(filters.evaluate_exclusion({flag: True}).excluded)
        self.assertTrue(filters.evaluate_exclusion({'topic_meta': {'excluded': True}}).excluded)

    def test_self_meta_exclusions_and_bridge_workspace_detection(self):
        for ctx in ({'cwd': '/code/PersonalAI'}, {'cwd': '/code/personal-ai'}, {'topic_id': 'agent-loop-build'}):
            with self.subTest(self_meta=ctx):
                result = filters.evaluate_exclusion(ctx)
                self.assertTrue(result.excluded)
                self.assertTrue(result.is_self_meta)
                self.assertEqual(result.reasons, ('personalai_or_agent_loop',))

        # PersonalAI/tower_agent_workspace/* must NOT be misclassified as personalai_or_agent_loop
        nested_workspace = {
            'cwd': '/code/PersonalAI/tower_agent_workspace/task-1',
            'project_root': '/code/PersonalAI',
            'project_name': 'PersonalAI',
        }
        nested_decision = filters.evaluate_exclusion(nested_workspace)
        self.assertFalse(nested_decision.excluded)
        self.assertFalse(nested_decision.is_self_meta)
        self.assertTrue(filters.is_bridge_workspace_session(nested_workspace))

        # Bridge/workspace contexts are not excluded, and is_bridge_workspace_session identifies them accurately
        bridge_cases = [
            ({'cwd': '/tmp/tower_agent_workspace/s'}, True),
            ({'is_tower_agent_workspace': True}, True),
            ({'workspace_kind': 'tower_agent_workspace'}, True),
            ({'topic_meta': {'source_kind': 'feishu_group'}}, True),
            ({'topic_meta': {'source_kind': 'feishu_dm'}}, True),
            ({'topic_meta': {'source_kind': 'manual'}}, False),
            ({'cwd': '/code/normal-project', 'project_name': 'demo'}, False),
        ]
        for ctx, expected_bridge in bridge_cases:
            with self.subTest(ctx=ctx):
                decision = filters.evaluate_exclusion(ctx)
                self.assertFalse(decision.excluded)
                self.assertFalse(decision.is_self_meta)
                self.assertIs(filters.is_bridge_workspace_session(ctx), expected_bridge)

    def test_completion_and_progress_fact_positive_and_negative_matrix(self):
        tid = 'agt_0123456789abcdef'
        uggt_url = f'http://uggt.bytedance.net/workbench?task={tid}'

        # Completion fact positives: uggt / MR / Libra / investigation / code fix with session_status
        comp_uggt = filters.classify_completion_fact(
            {'title': '知微厂商分析'},
            assistant_text=f'知微分析单 {tid} 排查结论已输出，定位到系统通知折叠逻辑',
            session_status='completed',
        )
        self.assertIsNotNone(comp_uggt)
        self.assertEqual(comp_uggt['trigger_reason'], 'session_completed_fact')
        self.assertEqual(comp_uggt['session_status'], 'completed')
        self.assertEqual(comp_uggt['uggt_urls'], [uggt_url])
        self.assertIn(f'uggt:{tid}', comp_uggt['entity_anchors'])

        comp_mr = filters.classify_completion_fact(
            {}, assistant_text=f'提交 MR 42 修复回退路径 {MR_URL}', session_status='idle',
        )
        self.assertIsNotNone(comp_mr)
        self.assertEqual(comp_mr['session_status'], 'idle')
        self.assertEqual(comp_mr['mr_urls'], [MR_URL])

        # Progress fact positives: running / waiting_confirmation / watching
        for status, text in (
            ('running', f'正在排查知微单 {tid}，已定位到厂商广播拦截入口'),
            ('waiting_confirmation', f'等待确认卡：请确认是否合并 {MR_URL} 并推进实验6120665'),
            ('watching', '观察中：实验6120665 灰度放量指标平稳，继续核验次日留存'),
        ):
            with self.subTest(status=status):
                pf = filters.classify_progress_fact({'title': '推进任务'}, session_status=status, assistant_text=text)
                self.assertIsNotNone(pf)
                self.assertEqual(pf['trigger_reason'], 'session_progress_fact')
                self.assertEqual(pf['session_status'], status)
                if status == 'running':
                    self.assertEqual(pf['uggt_urls'], [uggt_url])
                    self.assertIn(f'uggt:{tid}', pf['entity_anchors'])

        # Strict anti-false-positive matrix for both progress and completion facts
        negatives = [
            ('pure_question', {}, '修复是指解决代码缺陷', '什么是修复'),
            ('pure_discussion_with_refs', {}, f'纯方案讨论：对比实验6120665和知微 {tid} 的架构取舍', ''),
            ('pure_failure_with_one_liner', {'summary_one_liner': '正在排查通知问题'}, '定位失败', ''),
            ('user_only_refs_no_progress', {}, '好的，收到', f'请看 1223_honor.txt 和 {tid}'),
            ('empty_shell', {'title': 'Example'}, '', ''),
        ]
        for label, ctx, assistant_text, user_text in negatives:
            with self.subTest(label=label):
                self.assertIsNone(filters.classify_progress_fact(
                    ctx, session_status='running', assistant_text=assistant_text, user_text=user_text,
                ))
                self.assertIsNone(filters.classify_completion_fact(
                    ctx, assistant_text=assistant_text, user_text=user_text,
                ))

    def test_five_negative_categories_never_create_todos(self):
        for text in ('纯问答：请合并 Codebase MR 42', '纯方案讨论：请合并 Codebase MR 42',
                     '建议你先优化配置：请合并 Codebase MR 42', 'AI 自审缺回执，请复核 MR',
                     '请回复用户并说明结果'):
            with self.subTest(text=text):
                self.assertIsNone(filters.classify_natural_followup({}, assistant_text=text))
        self.assertIsNone(filters.classify_natural_followup({}, user_text='什么是 SQLite',
                                                          assistant_text='请合并 Codebase MR 42'))

    def test_concrete_owner_action_and_structured_ledger(self):
        result = filters.classify_natural_followup({}, assistant_text='请合并 Codebase MR 42')
        self.assertIsNotNone(result)
        self.assertEqual(result['next_action'], '合并 Codebase MR 42')
        ledger = {'goal_ledger': {'items': [{'status': 'waiting_owner', 'owner': 'human',
                                           'next_action': '合并 Codebase MR 42'}]}}
        self.assertEqual(filters.classify_natural_followup(ledger)['next_action'], '合并 Codebase MR 42')
        self.assertIsNone(filters.classify_natural_followup({}, assistant_text='发布完成，无需用户操作'))

    def test_required_codebase_owner_action_is_recognized(self):
        result = filters.classify_natural_followup({}, assistant_text='请在 Codebase 合并并审批该 MR')
        self.assertIsNotNone(result, 'Concrete owner-assigned Codebase MR action must be recognized')
        self.assertEqual(result['next_action'], '在 Codebase 合并并审批该 MR')

    def test_model_cannot_change_action_or_smuggle_negative_categories(self):
        text = '请合并 Codebase MR 42'
        baseline = filters.classify_natural_followup({}, assistant_text=text)
        self.assertIsNotNone(baseline)
        for title in ('纯问答', '纯方案讨论', '建议你优化', 'AI 自审缺回执', '回复用户'):
            callback = lambda *a, **k: dict(title=title, summary=title, next_action=baseline['next_action'])
            self.assertEqual(filters.classify_natural_followup({}, assistant_text=text, model_classifier=callback), baseline)
        callback = lambda *a, **k: dict(title='Invented', next_action='发布另一实验')
        self.assertEqual(filters.classify_natural_followup({}, assistant_text=text, model_classifier=callback), baseline)
        callback = unittest.mock.Mock()
        self.assertIsNone(filters.classify_natural_followup({}, assistant_text='纯问答', model_classifier=callback))
        callback.assert_not_called()


class StoreTests(IsolatedCase):
    def test_drop_outbox_item_compare_and_swap(self):
        store = TodoSinkStore(self.data)
        first = event()
        store.enqueue_event(first, now=1)
        self.assertFalse(store.drop_outbox_item(first['canonical_key'], 'wrong'))
        self.assertEqual(len(store.list_pending_outbox()), 1)
        replacement = event(seq=2)
        store.enqueue_event(replacement, now=1)
        self.assertFalse(store.drop_outbox_item(first['canonical_key'], first['event_id']))
        self.assertTrue(store.drop_outbox_item(replacement['canonical_key'], replacement['event_id']))
        self.assertEqual(store.list_pending_outbox(), [])

    def test_three_namespaces_fact_ack_and_excluded_cleanup(self):
        store = TodoSinkStore(self.data)
        for e in (event(), watch_event(), fact_event()):
            store.enqueue_event(e, fingerprint='completion-fp', now=1)
        pending = store.list_pending_outbox()
        self.assertEqual({v['store_key'] for v in pending},
                         {'tower:devbox:session-1', 'tower_watch:libra:6120665', 'fact:tower:devbox:session-1'})
        results = {v['event_id']: {'outcome': {'upsert': 'upserted', 'fact': 'fact_saved'}[v['event_type']]}
                   for v in pending}
        self.assertEqual(store.ack_batch_results(pending, results, now=2)['removed'], 3)
        state = store.get_fact_state('devbox', 'session-1')
        self.assertEqual(state['pushed_active'], 0)
        self.assertEqual(state['last_fingerprint'], 'completion-fp')
        self.assertNotIn('fact:tower:devbox:session-1', {v['canonical_key'] for v in store.list_pushed_active()})
        close = schema.build_sanitized_excluded_close_event(node='devbox', session_id='session-1',
                                                          event_seq=5, ui_base_url='http://localhost:19001')
        store.enqueue_event(close, now=3)
        pending = store.list_pending_outbox()
        store.ack_batch_results(pending, {close['event_id']: {'outcome': 'closed'}}, now=4)
        self.assertFalse(store.has_pushed_fact('devbox', 'session-1'))
        self.assertEqual(store.get_fact_state('devbox', 'session-1')['last_fingerprint'], '')
        self.assertEqual(store.get_session_state('tower_watch:libra:6120665')['pushed_active'], 1)

    def test_watch_key_bidirectional_and_ack_optional_identity(self):
        store = TodoSinkStore(self.data)
        for invalid in (dict(event(), trigger_reason='external_watch'),
                        dict(event(), canonical_key='tower_watch:libra:6120665')):
            with self.assertRaises(ValueError):
                store.enqueue_event(invalid, now=1)
        e = event()
        store.enqueue_event(e, now=1)
        items = store.list_pending_outbox()
        self.assertEqual(store.ack_batch_results(items, {e['event_id']: {'canonical_key': 'wrong',
                                                                       'outcome': 'upserted'}}, now=2)['removed'], 0)
        self.assertEqual(store.ack_batch_results(items, {e['event_id']: {'outcome': 'upserted'}}, now=2)['removed'], 1)

    def setUp(self):
        super().setUp()
        self.store = TodoSinkStore(self.data)

    def test_current_initialization_and_upgrade_from_each_old_version(self):
        for version in range(1, db_schema.SCHEMA_VERSION):
            data = self.root / f'v{version}'
            data.mkdir()
            target = data / db_schema.DB_FILENAME
            with sqlite3.connect(target) as conn:
                for number, name, ddl in db_schema.MIGRATIONS:
                    if number <= version:
                        conn.executescript(ddl)
                        conn.execute('INSERT INTO schema_migrations VALUES(?,?,?)', (number, name, 0))
                conn.execute(f'PRAGMA user_version={version}')
                conn.execute("INSERT INTO runtime_kv VALUES('sentinel','42',0)")
                if version >= 5:
                    conn.execute("INSERT INTO todo_sink_meta(key,value_int,updated_at) VALUES('sentinel',42,0)")
            self.assertGreater(TodoSinkStore(data).next_event_seq(now=1), 0)
            with open_db(data) as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], db_schema.SCHEMA_VERSION)
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertTrue({'todo_sink_meta', 'todo_sink_outbox', 'todo_sink_sessions',
                                 'todo_sink_checkpoint_outbox', 'todo_sink_checkpoint_state'} <= tables)
                self.assertEqual(conn.execute("SELECT value_json FROM runtime_kv WHERE key='sentinel'").fetchone()[0], '42')
                if version >= 5:
                    self.assertEqual(conn.execute("SELECT value_int FROM todo_sink_meta WHERE key='sentinel'").fetchone()[0], 42)
            close_wal_keeper(data)
        self.assertGreater(self.store.next_event_seq(now=1), 0)

    def test_monotonic_sequence_restart_clock_regression_and_threads(self):
        first = self.store.next_event_seq(now=10)
        restarted = TodoSinkStore(self.data)
        self.assertGreater(restarted.next_event_seq(now=1), first)
        with ThreadPoolExecutor(max_workers=4) as pool:
            values = list(pool.map(lambda _: TodoSinkStore(self.data).next_event_seq(now=1), range(12)))
        self.assertEqual(len(set(values)), 12)
        self.assertEqual(sorted(values), list(range(first + 2, first + 14)))

    def test_coalescing_stale_duplicate_and_same_sequence_close_wins(self):
        self.store.enqueue_event(event(1))
        self.assertEqual(self.store.enqueue_event(event(2))['action'], 'coalesced')
        self.assertEqual(self.store.enqueue_event(event(1))['action'], 'ignored_stale')
        self.assertEqual(self.store.enqueue_event(event(2))['action'], 'ignored_duplicate')
        self.assertEqual(self.store.enqueue_event(event(2, kind='close'))['action'], 'coalesced')
        self.assertEqual(self.store.enqueue_event(event(2))['action'], 'ignored_duplicate')
        pending = self.store.list_pending_outbox()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['event_type'], 'close')

    def test_ack_cas_preserves_new_event_and_monotonic_session_state(self):
        self.store.enqueue_event(event(1), now=1)
        old = self.store.claim_due_batch(now=1)
        self.store.enqueue_event(event(2), now=1)
        counts = self.store.ack_batch_results(old, {old[0]['event_id']: 'upserted'}, now=2)
        self.assertEqual(counts['removed'], 0)
        self.assertEqual(self.store.list_pending_outbox()[0]['event_seq'], 2)
        new = self.store.claim_due_batch(now=2)
        self.assertEqual(self.store.ack_batch_results(new, {new[0]['event_id']: 'upserted'})['removed'], 1)
        self.store.ack_batch_results(old, {old[0]['event_id']: 'upserted'})
        self.assertEqual(self.store.get_session_state(event()['canonical_key'])['last_event_seq'], 2)

    def test_retry_exponential_due_time_and_cas(self):
        self.store.enqueue_event(event(), now=10)
        batch = self.store.claim_due_batch(now=10)
        self.assertEqual(self.store.mark_batch_retry(batch, 'safe network failure', now=10), 1)
        first = self.store.list_pending_outbox()[0]['next_retry_at']
        self.assertEqual(first, 14)
        self.assertEqual(self.store.claim_due_batch(now=first - 0.01), [])
        self.assertEqual(len(self.store.claim_due_batch(now=first)), 1)
        self.store.mark_batch_retry(batch, 'safe network failure', now=first)
        second = self.store.list_pending_outbox()[0]
        self.assertEqual(second['next_retry_at'] - first, 8)
        self.assertEqual(second['attempts'], 2)
        self.store.enqueue_event(event(2), now=20)
        self.assertEqual(self.store.mark_batch_retry(batch, 'old failure', now=20), 0)
        self.assertEqual(self.store.list_pending_outbox()[0]['attempts'], 0)

    def test_drop_unpushed_and_restart_preserves_outbox_and_session_state(self):
        self.store.enqueue_event(event(), now=1)
        key = event()['canonical_key']
        self.assertEqual(self.store.drop_unsent_if_unpushed(key), {'was_pushed': False, 'dropped_unsent': True})
        self.store.enqueue_event(event(2), fingerprint='stable-fingerprint', now=1)
        batch = self.store.claim_due_batch(now=1)
        self.store.ack_batch_results(batch, {batch[0]['event_id']: 'upserted'}, now=2)
        self.store.enqueue_event(event(3), now=3)
        self.assertEqual(self.store.drop_unsent_if_unpushed(key), {'was_pushed': True, 'dropped_unsent': False})
        restarted = TodoSinkStore(self.data)
        self.assertEqual(restarted.list_pending_outbox(), self.store.list_pending_outbox())
        self.assertEqual(restarted.get_session_state(key), self.store.get_session_state(key))
        self.assertEqual(restarted.get_session_state(key)['last_fingerprint'], 'stable-fingerprint')
        self.assertEqual(restarted.get_stats()['pushed_active'], 1)
        self.store.enqueue_event(event(4, kind='close'), now=4)
        batch = self.store.claim_due_batch(now=4)
        self.store.ack_batch_results(batch, {batch[0]['event_id']: 'closed'})
        self.assertFalse(self.store.get_session_state(key)['pushed_active'])

    def test_ack_rejects_wrong_identity_outcome_and_counts_unsafe(self):
        self.store.enqueue_event(event(), now=1)
        batch = self.store.claim_due_batch(now=1)
        eid = batch[0]['event_id']
        for result in ({'canonical_key': 'wrong', 'outcome': 'upserted'}, 'closed', 'unknown'):
            self.assertEqual(self.store.ack_batch_results(batch, {eid: result})['removed'], 0)
        self.assertEqual(self.store.ack_batch_results(batch, {eid: 'rejected_unsafe'})['removed'], 1)
        self.assertEqual(self.store.get_stats()['rejected_unsafe'], 1)
        self.assertIsNone(self.store.get_session_state(event()['canonical_key']))


@contextmanager
def mock_http(status=200, delay=0, invalid=False):
    received = []
    gate = threading.Event()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            received.append((self.path, dict(self.headers), payload))
            if delay:
                gate.wait(delay)
            results = [dict(event_id=e['event_id'], canonical_key=e['canonical_key'], outcome='upserted')
                       for e in payload['events']]
            body = client.encode_json({'ok': True, 'data': dict(accepted=len(results), upserted=len(results),
                closed=0, ignored_stale=0, rejected_unsafe=0, results=results)})
            if invalid:
                body = b'unit-only-ingest-secret invalid response'
            try:
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header('Location', '/must-not-follow')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        def do_GET(self):
            received.append(('REDIRECT_FOLLOWED', {}, {}))
            self.send_error(500)
    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/api/focus/tower/events', received
    finally:
        gate.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        if thread.is_alive():
            raise AssertionError('Mock HTTP thread did not stop')


class ClientTests(IsolatedCase):
    def test_fact_response_counters_and_type_mismatch(self):
        def response(e, outcome, **extra):
            data = dict(accepted=1, upserted=int(outcome == 'upserted'), closed=0,
                        ignored_stale=0, rejected_unsafe=0,
                        results=[dict(event_id=e['event_id'], canonical_key=e['canonical_key'], outcome=outcome)])
            data.update(extra)
            return client.encode_json(dict(ok=True, data=data))
        fact = fact_event()
        parsed = client._parse_response(response(fact, 'fact_saved', facts_saved=1), [fact])
        self.assertEqual(parsed.facts_saved, 1)
        self.assertEqual(parsed.results[0]['outcome'], 'fact_saved')
        self.assertTrue(client._parse_response(response(event(), 'upserted'), [event()]).ok)
        for changes in ({}, {'facts_saved': True}, {'facts_saved': -1}, {'facts_saved': '1'}, {'facts_saved': None}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                client._parse_response(response(fact, 'fact_saved', **changes), [fact])
        for e, outcome in ((fact, 'upserted'), (event(), 'fact_saved')):
            with self.assertRaises(ValueError):
                client._parse_response(response(e, outcome, facts_saved=1), [e])

    def test_loopback_200_contract_headers_and_parsing(self):
        with mock_http() as (url, calls):
            result = client.post_tower_events(url, 'unit-only-ingest-secret', 'devbox', [event()])
        self.assertTrue(result.ok)
        self.assertEqual(result.accepted, 1)
        self.assertEqual(result.results_by_id[event()['event_id']]['outcome'], 'upserted')
        self.assertEqual(calls[0][1]['Content-Type'], 'application/json')
        self.assertEqual(calls[0][1]['X-Focus-Ingest-Token'], 'unit-only-ingest-secret')
        self.assertEqual(calls[0][2]['schema_version'], 1)

    def test_all_redirects_blocked_without_following(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status), mock_http(status=status) as (url, calls):
                result = client.post_tower_events(url, 'unit-only-ingest-secret', 'devbox', [event()])
                self.assertFalse(result.ok)
                self.assertEqual(result.http_status, status)
                self.assertEqual(len(calls), 1)
                self.assertNotIn('unit-only-ingest-secret', repr(result))

    def test_timeout_clamped_at_five_seconds_without_external_request(self):
        opener = unittest.mock.Mock()
        opener.open.side_effect = TimeoutError('unit-only-ingest-secret')
        with patch.object(client.request, 'build_opener', return_value=opener):
            result = client.post_tower_events('http://127.0.0.1:19001/events',
                'unit-only-ingest-secret', 'devbox', [event()], timeout=999)
        self.assertEqual(opener.open.call_args.kwargs['timeout'], 5.0)
        self.assertTrue(result.retryable)
        self.assertNotIn('unit-only-ingest-secret', repr(result))

    def test_real_slow_loopback_response_is_interrupted(self):
        with mock_http(delay=1) as (url, calls):
            started = time.monotonic()
            result = client.post_tower_events(url, 'unit-only-ingest-secret', 'devbox', [event()], timeout=0.1)
            elapsed = time.monotonic() - started
            self.assertFalse(result.ok)
            self.assertTrue(result.retryable)
            self.assertLess(elapsed, 0.8)
            self.assertEqual(len(calls), 1)

    def test_response_identity_counters_and_outcome_validation(self):
        good = dict(ok=True, data=dict(accepted=1, upserted=1, closed=0, ignored_stale=0,
                    rejected_unsafe=0, results=[dict(event_id=event()['event_id'],
                    canonical_key=event()['canonical_key'], outcome='upserted')]))
        self.assertTrue(client._parse_response(client.encode_json(good), [event()]).ok)
        for changes in ({'accepted': True}, {'accepted': -1}, {'results': []},
                        {'results': [dict(event_id='wrong', canonical_key=event()['canonical_key'], outcome='upserted')]},
                        {'results': [dict(event_id=event()['event_id'], canonical_key='wrong', outcome='upserted')]},
                        {'results': [dict(event_id=event()['event_id'], canonical_key=event()['canonical_key'], outcome='closed')]}):
            invalid = dict(good, data=dict(good['data'], **changes))
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                client._parse_response(client.encode_json(invalid), [event()])

    def test_error_bodies_and_invalid_response_never_echo_token(self):
        for status in (200, 401, 403, 429, 500):
            with mock_http(status=status, invalid=True) as (url, _):
                result = client.post_tower_events(url, 'unit-only-ingest-secret', 'devbox', [event()])
                self.assertFalse(result.ok)
                self.assertNotIn('unit-only-ingest-secret', repr(result))
                self.assertEqual(result.results, [])


class TodoSinkBatchTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.service = TodoSinkService(SimpleNamespace(), data_dir=self.data)
        self.service._enabled = True
        for override in (
            patch.object(self.service, '_load_config', return_value=config.TodoSinkConfig(enabled=True)),
            patch.object(self.service, '_pending', return_value={}),
            patch.object(self.service, '_current', return_value=(None, None, 0)),
        ):
            override.start()
            self.addCleanup(override.stop)

    def test_batch_evaluates_last_command_only_and_reuses_hidden_sessions(self):
        for stamp in range(10):
            self.service._submit('evaluate', 'same', stamp)
        self.service._submit('evaluate', 'other', 10)
        hidden = {'deploy'}
        def evaluate_session(board, sid, **kwargs):
            return {'session_id': sid, 'kind': 'noop'}

        with patch('tatai.core.todo_sink.service._hidden_deploys', return_value=hidden) as lookup, \
             patch('tatai.core.todo_sink.service.evaluate_session_todo', side_effect=evaluate_session) as evaluate, \
             patch.object(self.service, '_apply', return_value='noop') as apply:
            self.assertEqual(self.service.process_pending_events(now=100)['processed'], 2)
        lookup.assert_called_once_with(self.service.board)
        self.assertEqual([call.args[1] for call in evaluate.call_args_list], ['same', 'other'])
        self.assertTrue(all(call.kwargs['hidden_deploys'] is hidden for call in evaluate.call_args_list))
        self.assertEqual([call.args[-1] for call in apply.call_args_list], [9, 10])

    def test_close_barrier_and_failed_command_precede_the_unprocessed_tail(self):
        for kind, sid, stamp in (
            ('evaluate', 's', 1), ('evaluate', 's', 2), ('close', 's', 3),
            ('evaluate', 's', 4), ('evaluate', 's', 5), ('watch', 's', 6),
        ):
            self.service._submit(kind, sid, stamp)
        seen = []

        def decisions(command, *args, **kwargs):
            seen.append(command[2])
            if seen == [2, 3]:
                raise sqlite3.OperationalError('retry')
            return ()

        with patch.object(self.service, '_command_decisions', side_effect=decisions):
            self.assertEqual(self.service.process_pending_events(now=100)['errors'], 1)
            self.service._submit('evaluate', 's', 7)
            self.assertEqual(self.service.process_pending_events(now=100)['processed'], 4)
        self.assertEqual(seen, [2, 3, 3, 5, 6, 7])

    def test_alias_and_deploy_barriers_preserve_order(self):
        for kind, sid, stamp in (
            ('evaluate', 'root', 1), ('watch', 'worker', 2), ('evaluate', 'root', 3),
            ('deploy', '/repo', 4), ('evaluate', 'root', 5),
        ):
            self.service._submit(kind, sid, stamp)
        with patch('tatai.core.todo_sink.service.resolve_session_root',
                   side_effect=lambda _, sid: 'root' if sid == 'worker' else sid), \
             patch.object(self.service, '_command_decisions', return_value=()) as commands:
            self.assertEqual(self.service.process_pending_events(now=100)['processed'], 5)
        self.assertEqual([call.args[0][2] for call in commands.call_args_list], [1, 2, 3, 4, 5])

    def test_idle_flush_does_not_read_token(self):
        with patch('tatai.core.todo_sink.service.load_ingest_token') as token:
            result = self.service.flush_once(now=100)
        self.assertTrue(result['enabled'])
        self.assertEqual(result['pending'], 0)
        token.assert_not_called()


class EvaluatorTests(IsolatedCase):
    def test_legacy_last_messages_four_tuple_compatibility(self):
        recent = ('已完成修复', '看日志', 123, 122, ('看日志',))
        with patch.object(evaluator, '_read_recent_messages', return_value=recent):
            self.assertEqual(evaluator._read_last_messages(SimpleNamespace(), {'session_id': 's'}), recent[:4])

    def context(self, **changes):
        ctx = dict(session_id='s', is_l4=False, is_self_meta=False, exclusion_reasons=(),
                   exists=True, archived=False, team={}, worktree={}, waiting_confirmation=False,
                   batch_history=[], related_ids={'s'}, integration_job={}, active_watches=[],
                   confirmation_at=120, completed_at=120, integrator_status='deploying', integrator_active_batch_id='b',
                   status='completed', goal_ledger={'items': []}, title='Release', project_name='tower',
                   source_rows={})
        ctx.update(changes)
        return ctx

    def evaluate(self, ctx, natural=True):
        board = SimpleNamespace(worktree_store=None)
        with patch.object(evaluator, 'extract_session_context', return_value=ctx), \
             patch.object(evaluator, '_visible', return_value=True), \
             patch.object(evaluator, '_hidden_deploys', return_value=set()), \
             patch.object(evaluator.teams, 'all_hidden_worker_session_ids', return_value=set()), \
             patch.object(evaluator.cli_continuations, 'all_child_ids', return_value=set()), \
             patch.object(evaluator, '_read_recent_messages', return_value=('请合并 Codebase MR 42', '完成改动', 120, 120, ('完成改动',))):
            return evaluator.evaluate_session_todo(board, 's', config=config.TodoSinkConfig(),
                                                   allow_natural_followup=natural)

    def batch(self, state, **changes):
        result = dict(batch_id='b', state=state, target_branch='main', sources=[{'session_id': 's'}], queued_at=110, started_at=115, blocked_at=120)
        result.update(changes)
        return result

    def test_exclusion_precedes_archive_waiting_deployment_and_natural(self):
        result = self.evaluate(self.context(exclusion_reasons=('privacy_blacklist',), is_l4=False, archived=True,
                                            waiting_confirmation=True, batch_history=[self.batch('blocked')]))
        self.assertEqual(result['kind'], 'excluded')
        self.assertNotIn('event_fields', result)

    def test_archive_missing_and_abandon_precede_lower_states(self):
        for changes in ({'archived': True}, {'exists': False}):
            result = self.evaluate(self.context(waiting_confirmation=True, **changes))
            self.assertEqual(result['event_fields']['trigger_reason'], 'session_archived')
        result = self.evaluate(self.context(worktree={'state': 'abandoned'}, waiting_confirmation=True))
        self.assertEqual(result['event_fields']['trigger_reason'], 'user_abandoned')
        result = self.evaluate(self.context(manual_stop_active=True, active_watches=[{}]))
        self.assertEqual(result['event_fields']['trigger_reason'], 'user_abandoned')

    def test_waiting_then_blocked_precede_watching_and_natural(self):
        result = self.evaluate(self.context(waiting_confirmation=True, batch_history=[self.batch('blocked')], active_watches=[{}]))
        self.assertEqual(result['event_fields']['trigger_reason'], 'waiting_confirmation')
        self.assertEqual(result['event_fields']['tier'], 'action_now')
        result = self.evaluate(self.context(batch_history=[self.batch('blocked')], active_watches=[{}]))
        self.assertEqual(result['event_fields']['trigger_reason'], 'deploy_blocked')
        self.assertEqual(result['event_fields']['tier'], 'action_now')

    def test_progress_then_watch_precede_natural_and_deferred_install_is_watching(self):
        for batch in (self.batch('started'), self.batch('blocked', deferred_install={'status': 'waiting'})):
            result = self.evaluate(self.context(batch_history=[batch], active_watches=[{}]))
            self.assertEqual(result['event_fields']['trigger_reason'], 'deploy_in_progress')
            self.assertEqual(result['event_fields']['tier'], 'watching')
        result = self.evaluate(self.context(active_watches=[{'created_at': 120}]))
        self.assertEqual(result['event_fields']['trigger_reason'], 'async_watch')
        self.assertEqual(result['event_fields']['tier'], 'watching')
        self.assertEqual(self.evaluate(self.context())['event_fields']['trigger_reason'], 'session_followup')
        self.assertEqual(self.evaluate(self.context(), natural=False)['kind'], 'noop')
        self.assertEqual(self.evaluate(self.context(status='running'))['kind'], 'noop')

    def test_superseded_matches_repo_branch_old_blocked_not_troubleshoot(self):
        def batch(sid, state, branch='main', **extra):
            return dict(state=state, target_branch=branch, sources=[{'session_id': sid}], **extra)
        history = [batch('old', 'blocked'), batch('other-branch', 'blocked', 'dev'),
                   batch('troubleshoot', 'blocked', kind='troubleshoot'),
                   batch('install-waiting', 'blocked', deferred_install={'status': 'waiting'}),
                   batch('dismissed', 'blocked', dismissed=True), batch('renewed', 'blocked'),
                   batch('new', 'settled', batch_id='settled', completed_at=100),
                   batch('renewed', 'started')]
        store = unittest.mock.Mock()
        store.get_repo_integrator.return_value = {'meta': {'batches': history}}
        store.list_integration_jobs.return_value = [
            dict(repo_root='/repo', target_branch='main', blocked_at=50, bound_session_id='old-job'),
            dict(repo_root='/other', target_branch='main', blocked_at=50, bound_session_id='other-repo'),
            dict(repo_root='/repo', target_branch='dev', blocked_at=50, bound_session_id='other-job-branch'),
            dict(repo_root='/repo', target_branch='main', blocked_at=150, bound_session_id='new-job')]
        result = evaluator.find_superseded_blocked_sessions(store, '/repo', 'main', settled_batch_id='settled')
        self.assertEqual(result, ['old'])
        store.get_repo_integrator.assert_called_with('/repo')
        store.list_integration_jobs.assert_not_called()
        self.assertEqual(evaluator.find_superseded_blocked_sessions(store, '/repo', 'main',
                         settled_batch_id='settled', exclude_session_ids=['old']), [])
        self.assertEqual(evaluator.find_superseded_blocked_sessions(store, '/repo', 'absent'), [])
        self.assertEqual(evaluator.find_superseded_blocked_sessions(store, '/repo', 'main', settled_batch_id='missing'), [])


if __name__ == '__main__':
    unittest.main()
