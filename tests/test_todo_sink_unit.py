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


class SchemaTests(IsolatedCase):
    def test_all_twelve_trigger_reasons_and_wrong_group(self):
        self.assertEqual(len(schema.TRIGGER_REASONS), 12)
        for trigger in schema.TRIGGER_REASONS:
            kind = 'upsert' if trigger in schema.UPSERT_TRIGGER_REASONS else 'close'
            if trigger == 'l4_or_excluded':
                valid = schema.build_sanitized_excluded_close_event(node='devbox', session_id='s',
                    event_seq=1, ui_base_url='http://localhost:19001')
            else:
                valid = event(kind=kind, trigger_reason=trigger)
            self.assertEqual(schema.validate_event(valid)['trigger_reason'], trigger)
            wrong = dict(event(kind='close' if kind == 'upsert' else 'upsert'), trigger_reason=trigger)
            with self.assertRaises(ValueError):
                schema.validate_event(wrong)
        with self.assertRaises(ValueError):
            event(trigger_reason='invented')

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
    def test_l4_and_non_l3_push_paths_are_lexically_filtered(self):
        self.assertTrue(filters.evaluate_exclusion({'is_l4': True}).is_l4)
        for name in ('Push_Android', 'Push_Android2', 'Push_Android3', 'Push_Android3_fix'):
            with self.subTest(name=name):
                result = filters.evaluate_exclusion({'cwd': '/code/' + name})
                self.assertTrue(result.excluded)
                self.assertTrue(result.is_l4)
        for name in ('Push_Android_L3', 'Push_Android_L3_2'):
            self.assertFalse(filters.evaluate_exclusion({'cwd': '/code/' + name}).excluded)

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

    def test_self_meta_projects_topics_feishu_and_agent_workspace(self):
        contexts = [{'cwd': '/code/PersonalAI'}, {'cwd': '/code/personal-ai'},
                    {'topic_id': 'agent-loop-build'}, {'cwd': '/tmp/tower_agent_workspace/s'},
                    {'is_tower_agent_workspace': True}, {'workspace_kind': 'tower_agent_workspace'}]
        contexts += [{'topic_meta': {'source_kind': kind}} for kind in ('feishu_group', 'feishu_dm', 'manual')]
        for ctx in contexts:
            with self.subTest(ctx=ctx):
                result = filters.evaluate_exclusion(ctx)
                self.assertTrue(result.excluded)
                self.assertTrue(result.is_self_meta)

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
    def setUp(self):
        super().setUp()
        self.store = TodoSinkStore(self.data)

    def test_v5_initialization_and_upgrade_from_each_old_version(self):
        for version in range(1, 5):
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
            self.assertGreater(TodoSinkStore(data).next_event_seq(now=1), 0)
            with open_db(data) as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 5)
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertTrue({'todo_sink_meta', 'todo_sink_outbox', 'todo_sink_sessions'} <= tables)
                self.assertEqual(conn.execute("SELECT value_json FROM runtime_kv WHERE key='sentinel'").fetchone()[0], '42')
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
    def context(self, **changes):
        ctx = dict(session_id='s', is_l4=False, is_self_meta=False, exclusion_reasons=(),
                   exists=True, archived=False, team={}, worktree={}, waiting_confirmation=False,
                   batch_history=[], related_ids={'s'}, integration_job={}, active_watches=[],
                   confirmation_at=120, completed_at=120, integrator_status='deploying', integrator_active_batch_id='b',
                   status='completed', goal_ledger={'items': []}, title='Release', project_name='tower')
        ctx.update(changes)
        return ctx

    def evaluate(self, ctx, natural=True):
        board = SimpleNamespace(worktree_store=None)
        with patch.object(evaluator, 'extract_session_context', return_value=ctx), \
             patch.object(evaluator, '_visible', return_value=True), \
             patch.object(evaluator, '_hidden_deploys', return_value=set()), \
             patch.object(evaluator.teams, 'all_hidden_worker_session_ids', return_value=set()), \
             patch.object(evaluator.cli_continuations, 'all_child_ids', return_value=set()), \
             patch.object(evaluator, '_read_last_messages', return_value=('请合并 Codebase MR 42', '完成改动', 120, 120)):
            return evaluator.evaluate_session_todo(board, 's', config=config.TodoSinkConfig(),
                                                   allow_natural_followup=natural)

    def batch(self, state, **changes):
        result = dict(batch_id='b', state=state, target_branch='main', sources=[{'session_id': 's'}], queued_at=110, started_at=115, blocked_at=120)
        result.update(changes)
        return result

    def test_exclusion_precedes_archive_waiting_deployment_and_natural(self):
        result = self.evaluate(self.context(exclusion_reasons=('l4',), is_l4=True, archived=True,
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
