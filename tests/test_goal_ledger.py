import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import concurrency, final_gate, goal_ledger as ledger, teams


def distilled_item(key, kind, text, status):
    return kind, dict(item_key=key, text=text, **({'status': status} if kind != 'north_star' else {}))


def distilled(*items):
    output = {'north_stars': [], 'constraints': [], 'subtasks': []}
    groups = {'north_star': 'north_stars', 'constraint': 'constraints', 'subtask': 'subtasks'}
    for kind, item in items:
        output[groups[kind]].append(item)
    return output


class GoalLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = patch.object(paths, 'DATA_DIR', self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sid = 'test-session'

    def record(self, text, **kwargs):
        return ledger.record_user_message(self.sid, text, **kwargs)

    def view(self):
        return ledger.get_session_ledger(self.sid)

    def catch_up(self, distiller=None, **kwargs):
        return ledger.catch_up_sync(self.sid, distiller=distiller, timeout=3, **kwargs)

    def test_manual_add_reopen_delete_current_epoch(self):
        first = ledger.add_item(self.sid, 'north_star', '目标  达标')
        again = ledger.add_item(self.sid, 'north_star', '目标 达标')
        self.assertEqual(first['item_key'], again['item_key'])
        self.assertRegex(first['item_key'], r'^g_[0-9a-f]{16}$')
        for kind, initial in (('north_star', 'pending'), ('constraint', 'active'), ('subtask', 'open')):
            ledger.add_item(self.sid, kind, '目标', item_key=kind)
            ledger.waive_item(self.sid, kind, '豁免依据')
            version = self.view()['ledger_version']
            self.assertTrue(ledger.reopen_item(self.sid, kind))
            item = next(i for i in self.view()['items'] if i['item_key'] == kind)
            self.assertEqual(item['status'], initial)
            self.assertEqual((item['evidence'], item['verified_tree_sha'], item['verified_seq']), ('', '', 0))
            self.assertEqual((item['source'], item['updated_by']), ('user', 'user'))
            self.assertEqual(self.view()['ledger_version'], version + 1)
        self.assertFalse(ledger.reopen_item(self.sid, 'missing'))
        self.assertTrue(ledger.delete_item(self.sid, 'subtask'))
        self.assertFalse(ledger.delete_item(self.sid, 'subtask'))
        ledger.archive_epoch(self.sid)
        self.assertFalse(ledger.delete_item(self.sid, 'north_star'))

    def test_verification_protects_waivers_and_concurrent_edits(self):
        for key in ('pass', 'fail', 'waived', 'edited'):
            ledger.add_item(self.sid, 'north_star', key, item_key=key)
        ledger.waive_item(self.sid, 'waived')
        snapshot = self.view()
        ledger.add_item(self.sid, 'north_star', '新人工要求', item_key='edited')
        ledger.bump_north_star_progress(self.sid)
        updates = [dict(item_key=key, status='passed', evidence='实测回执')
                   for key in ('pass', 'waived', 'edited')]
        updates += [dict(item_key='fail', status='failed', evidence='未通过'),
                    dict(item_key='fail', status='passed', evidence=''),
                    dict(item_key='pass', status='waived')]
        self.assertEqual(ledger.apply_verification_updates(
            self.sid, updates, snapshot=snapshot, verified_tree_sha='v1', verified_seq=7), 2)
        items = {i['item_key']: i for i in self.view()['items']}
        self.assertEqual(items['pass']['verified_seq'], 7)
        self.assertEqual(items['pass']['verified_tree_sha'], 'v1')
        self.assertEqual(items['fail']['status'], 'failed')
        self.assertEqual(items['waived']['status'], 'waived')
        self.assertEqual(items['edited']['status'], 'pending')
        self.assertEqual(self.view()['north_star_progress_turns'], 0)
        self.assertTrue(ledger.reopen_item(self.sid, 'pass'))
        item = next(i for i in self.view()['items'] if i['item_key'] == 'pass')
        self.assertEqual((item['evidence'], item['verified_tree_sha'], item['verified_seq']), ('', '', 0))

    def test_progress_is_counted_by_orchestrator_not_user_messages(self):
        self.record('用户补充详细要求')
        self.record('用户继续补充要求')
        self.assertEqual(self.view()['north_star_progress_turns'], 0)
        self.assertEqual(ledger.bump_north_star_progress(self.sid), 1)
        self.assertEqual(ledger.bump_north_star_progress(self.sid), 2)
        self.assertEqual(ledger.bump_north_star_progress(self.sid, progressed=True), 0)

    def test_empty_injection_and_public_counts_and_compact_prompt(self):
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid, force=True))
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid, compaction_marker='1'))
        for status in ('pending', 'passed', 'stale', 'failed', 'waived'):
            ledger.upsert_item(self.sid, status, 'north_star', status, status=status,
                               evidence='实测' if status == 'passed' else '',
                               verified_tree_sha='v1' if status == 'passed' else '')
        for kind, status, text in (('constraint', 'active', '生效约束'),
                                   ('constraint', 'retired', '退役约束'),
                                   ('subtask', 'open', '未完子任务'),
                                   ('subtask', 'folded', '折叠子任务')):
            ledger.upsert_item(self.sid, status, kind, text, status=status)
        messages = ['第一条未入账原话', '中间未入账原话', '最后未入账原话']
        for message in messages:
            self.record(message, assistant_context='仅供蒸馏解析的上下文')
        public = ledger.serialize_public_ledger(self.sid)
        self.assertNotIn('raw_index_path', public)
        self.assertTrue(all(set(row) == {'seq', 'text', 'source', 'created_at'}
                            for row in public['pending_messages']))
        self.assertEqual(public['counts'], dict(north_star_open=1, north_star_passed=1,
            north_star_stale=1, north_star_failed=1, north_star_waived=1,
            constraints_active=1, subtasks_open=1, subtasks_folded=1, pending_raw=3))
        full = ledger.format_prompt_block(self.sid, include_folded=True)
        compact = ledger.format_prompt_block(self.sid)
        self.assertIn("另有 2 条", compact)
        for text in ('退役约束', '折叠子任务'):
            self.assertIn(text, full)
            self.assertNotIn(text, compact)
        self.assertTrue(all(message in compact for message in messages))

    def test_request_id_deduplicates_across_sources(self):
        first = self.record('保留所有用户原话', request_id='req-1', source='board')
        second = self.record('包装后的宿主提示', request_id='req-1', source='hook')
        self.assertEqual(first['seq'], second['seq'])
        self.assertFalse(second['inserted'])
        self.assertEqual(self.view()['ledger_version'], 1)
        self.assertEqual([row['text'] for row in self.view()['pending_messages']], ['保留所有用户原话'])
        path = Path(self.view()['raw_index_path'])
        self.assertEqual(path.read_text().count('保留所有用户原话'), 1)
        self.assertNotIn('包装后的宿主提示', path.read_text())
        for target, mode in ((path, 0o600), (path.parent, 0o700),
                             (self.root / 'goal-ledger.sqlite3', 0o600)):
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), mode)
        with closing(sqlite3.connect(self.root / 'goal-ledger.sqlite3')) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_acknowledgements_and_automatic_prompts_do_not_enqueue(self):
        with patch.object(ledger, 'schedule_distill') as schedule:
            for text in ('继续', '好的', '<tower-post-deploy-report>自动回执</tower-post-deploy-report>'):
                row = self.record(text, request_id=text, trigger_distill=True)
                self.assertTrue(row['inserted'])
                self.assertFalse(row['substantive'])
            schedule.assert_not_called()
        state = self.view()
        self.assertFalse(state['pending_messages'])
        self.assertEqual(state['last_raw_seq'], 0)
        self.assertEqual(state['ledger_version'], 0)
        self.assertFalse(Path(state['raw_index_path']).exists())

    def test_delayed_and_failed_distillation_preserves_every_message(self):
        started = threading.Event()
        release = threading.Event()
        batches = []

        def distill(payload):
            batches.append([row['text'] for row in payload['pending_messages']])
            started.set()
            if not release.wait(3):
                raise AssertionError('test did not release distiller')
            raise ValueError('invalid model response')

        messages = ('保留第一条原话', '中间原话带空白\n   \n' + '甲' * 10000, '必须保留最后一条')
        ledger.upsert_item(self.sid, 'full-card', 'north_star', '充实目标卡' * 10000)
        self.record(messages[0], trigger_distill=True, distiller=distill)
        done = ledger._jobs[(self.root.resolve(), self.sid)]['done']
        try:
            self.assertTrue(started.wait(3))
            for message in messages[1:]:
                self.record(message, trigger_distill=True, distiller=distill)
            self.assertEqual(self.view()['distill_status'], 'running')
            block = ledger.format_prompt_block(self.sid)
            self.assertEqual([block.index(message) for message in messages],
                             sorted(block.index(message) for message in messages))
            self.assertIn(self.view()['raw_index_path'], block)
        finally:
            release.set()
            self.assertTrue(done.wait(3))
        result = self.view()
        self.assertEqual(result['distill_status'], 'failed')
        self.assertEqual(result['distilled_seq'], 0)
        self.assertEqual([row['text'] for row in result['pending_messages']], list(messages))
        self.assertEqual(batches, [[messages[0]], list(messages)])
        block = ledger.format_prompt_block(result)
        self.assertTrue(all(message in block for message in messages))

    def test_success_continues_with_only_new_messages_and_protects_user_edit(self):
        started = threading.Event()
        release = threading.Event()
        observed = []

        def distill(payload):
            pending = payload['pending_messages']
            observed.append([row['seq'] for row in pending])
            if len(observed) == 1:
                started.set()
                if not release.wait(3):
                    raise AssertionError('test did not release distiller')
                return distilled(
                    distilled_item('manual', 'constraint', '尝试改写人工要求', 'retired'),
                    distilled_item('north', 'north_star', '四项指标应全部达到', 'pending'),
                )
            return distilled(distilled_item('patch', 'subtask', '临时修复故障', 'open'))

        ledger.upsert_item(self.sid, 'manual', 'constraint', '初始人工红线')
        first = self.record('四项指标必须全部达标', trigger_distill=True, distiller=distill)
        try:
            self.assertTrue(started.wait(3))
            ledger.upsert_item(self.sid, 'manual', 'constraint', '人工已确认的新红线')
            later = self.record('先临时修复故障')
            self.assertFalse(ledger.schedule_distill(self.sid, distiller=distill))
        finally:
            release.set()
            result = self.catch_up(distill)
        self.assertEqual(observed, [[first['seq']], [later['seq']]])
        self.assertEqual(result['distilled_seq'], later['seq'])
        self.assertEqual(result['distill_status'], 'idle')
        self.assertFalse(result['pending_messages'])
        items = {item['item_key']: item for item in result['items']}
        self.assertEqual((items['manual']['text'], items['manual']['status'], items['manual']['source']),
                         ('人工已确认的新红线', 'active', 'user'))
        self.assertEqual((items['north']['kind'], items['patch']['kind']), ('north_star', 'subtask'))

    def test_invalid_schema_and_cross_kind_edits_preserve_watermark(self):
        first = self.record('总目标是让四项指标达标')
        result = self.catch_up(lambda _: distilled(
            distilled_item('north', 'north_star', '四项达标', 'pending'),
        ))
        self.assertEqual(result['distilled_seq'], first['seq'])
        second = self.record('先临时修个小问题')
        for output in (
            dict(distilled(), extra='unexpected'),
            distilled(distilled_item('new', 'constraint', '本批合法增量', 'active'),
                      distilled_item('north', 'subtask', '误覆盖总目标', 'open')),
            distilled(distilled_item('other', 'constraint', '状态错误', 'open')),
            dict(distilled(), north_stars=[dict(item_key='other', text='冒充通过', status='passed')]),
            dict(distilled(), subtasks=[dict(item_key='other', text=' 错误空白 ', status='folded')]),
            dict(distilled(), subtasks=[dict(item_key=' ', text='无键', status='open')]),
            {'north_stars': [], 'constraints': []},
        ):
            with self.subTest(output=output):
                result = self.catch_up(lambda _: output)
                self.assertEqual(result['distill_status'], 'failed')
                self.assertEqual(result['distilled_seq'], first['seq'])
                self.assertEqual(result['pending_messages'][0]['seq'], second['seq'])
                self.assertEqual([item['text'] for item in result['items']], ['四项达标'])

    def test_duplicate_item_key_across_groups_keeps_queue_intact(self):
        self.record('要求不同类型使用独立键')
        rejected = self.catch_up(lambda _: distilled(
            distilled_item('duplicate', 'north_star', '验收须通过', 'pending'),
            distilled_item('duplicate', 'constraint', '尊重原话', 'active'),
        ))
        self.assertEqual(rejected['distill_status'], 'failed')
        self.assertIn('重复', rejected['distill_error'])
        self.assertEqual(rejected['distilled_seq'], 0)
        self.assertEqual(len(rejected['pending_messages']), 1)
        self.assertFalse(rejected['items'])

    def test_chunked_distillation_preserves_order_and_stops_on_failed_chunk(self):
        ledger.add_item(self.sid, 'north_star', '人工目标', item_key='locked')
        ledger.upsert_item(self.sid, 'old', 'subtask', '旧任务' * 100, status='folded')
        original = [f'第 {i} 条完整用户要求' + '甲' * 1000 for i in range(27)]
        seqs = [self.record(text, assistant_context='上下文' * 200)['seq'] for text in original]
        seen = []

        def distill(payload):
            seen.append(payload)
            if len(seen) == 2:
                raise ValueError('本批无法解析')
            return distilled()

        failed = self.catch_up(distill)
        self.assertEqual(failed['distilled_seq'], seqs[11])
        self.assertEqual(failed['distill_status'], 'failed')
        self.assertEqual([row['seq'] for row in failed['pending_messages']], seqs[12:])

        def resume(payload):
            seen.append(payload)
            return distilled()

        done = self.catch_up(resume)
        self.assertEqual(done['distilled_seq'], seqs[-1])
        self.assertFalse(done['pending_messages'])
        self.assertEqual([part['distilled_seq'] for part in seen], [0, seqs[11], seqs[11], seqs[23]])
        expected = [seqs[:12], seqs[12:24], seqs[12:24], seqs[24:]]
        for part, group in zip(seen, expected, strict=True):
            self.assertEqual([row['seq'] for row in part['pending_messages']], group)
            self.assertEqual([row['text'] for row in part['pending_messages']],
                             [original[seqs.index(seq)] for seq in group])
            self.assertTrue(all(len(row['assistant_context']) == 500 for row in part['pending_messages']))
        self.assertEqual(seen[0]['north_stars'], [dict(item_key='locked', text='人工目标', locked=True)])
        folded, = seen[0]['subtasks']
        self.assertEqual(set(folded), {'item_key', 'text', 'status', 'locked'})
        self.assertEqual(len(folded['text']), 160)

    def test_test_guard_skips_real_background_and_keeps_mocked_distillation(self):
        with patch.dict(os.environ, {'TATAI_TEST_GUARD_LOG': 'guard-test'}):
            self.assertTrue(ledger.is_distill_suppressed_by_test_guard())
            self.assertFalse(ledger.is_distill_suppressed_by_test_guard(lambda _: distilled()))
            with patch.object(final_gate, 'run_readonly_structured_call'):
                self.assertFalse(ledger.is_distill_suppressed_by_test_guard())
            first = self.record('无替身的后台蒸馏不得启动')
            with patch.object(ledger.threading, 'Thread') as thread:
                self.assertFalse(ledger.schedule_distill(self.sid))
                self.assertEqual(self.catch_up()['distilled_seq'], 0)
                thread.assert_not_called()
            with patch.object(ledger, '_default_distill', return_value=distilled()) as mock:
                self.assertEqual(self.catch_up()['distilled_seq'], first['seq'])
                mock.assert_called_once()
            second = self.record('自定义蒸馏器仍可启动')
            self.assertEqual(self.catch_up(lambda _: distilled())['distilled_seq'], second['seq'])

    def test_public_summaries_batch_and_exclude_empty_or_archived_sessions(self):
        path = self.root / 'goal-ledger.sqlite3'
        self.assertEqual(ledger.list_public_ledger_summaries([self.sid]), {})
        self.assertFalse(path.exists())
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('CREATE TABLE unrelated (id INTEGER)')
        self.assertEqual(ledger.list_public_ledger_summaries([self.sid]), {})
        ledger.add_item(self.sid, 'constraint', '仅有历史状态的条目', item_key='retired')
        ledger.upsert_item(self.sid, 'retired', 'constraint', '已退休条目', status='retired')
        ledger.record_user_message('empty', '继续')
        ledger.record_user_message('archived', '归档掉旧目标')
        ledger.archive_epoch('archived')
        ledger.record_user_message('pending', '仅有待入账原话', assistant_context='内部上下文')
        ids = [self.sid, 'empty', 'archived'] + [f'missing-{i}' for i in range(420)] + ['pending', self.sid]
        real_connect = sqlite3.connect
        selects = []

        def connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(lambda sql: selects.append(sql) if sql.startswith('SELECT') else None)
            return conn

        # Force the next lease to open a traced connection.
        ledger.close_pool(self.root)
        with patch.object(ledger.sqlite3, 'connect', side_effect=connect):
            summary = ledger.list_public_ledger_summaries(iter(ids))
        self.assertEqual(len(selects), 2)
        self.assertEqual(set(summary), {self.sid, 'pending', 'archived'})
        archived = summary['archived']
        self.assertEqual(archived['epoch'], 2)
        self.assertTrue(archived['slim'])
        self.assertTrue(all(count == 0 for count in archived['counts'].values()))
        self.assertTrue(summary[self.sid]['slim'])
        self.assertEqual(summary[self.sid]['counts'], ledger.serialize_public_ledger(self.sid)['counts'])
        self.assertEqual(summary['pending']['counts']['pending_raw'], 1)
        self.assertNotIn('pending_messages', summary['pending'])
        self.assertNotIn('raw_index_path', summary['pending'])

    def test_edit_verified_north_star_resets_old_evidence(self):
        ledger.add_item(self.sid, 'north_star', '原目标', item_key='verified', requires_human=True)
        for status in ('passed', 'stale'):
            with self.subTest(status=status):
                ledger.apply_verification_updates(self.sid, [dict(item_key='verified', status='passed', evidence='实测')],
                                                  verified_tree_sha='v1', verified_seq=7)
                if status == 'stale':
                    ledger.mark_passed_items_stale(self.sid, 'v2')
                before = self.view()
                current, = before['items']
                kept = ledger.edit_item(self.sid, 'verified', current['text'])
                self.assertEqual((kept['status'], kept['evidence'], kept['verified_seq']), (status, '实测', 7))
                updated = ledger.edit_item(self.sid, 'verified', f'更新后的目标 {status}')
                self.assertEqual((updated['status'], updated['evidence'],
                                  updated['verified_tree_sha'], updated['verified_seq']), ('pending', '', '', 0))
                self.assertEqual((updated['source'], updated['updated_by'], updated['requires_human']),
                                 ('user', 'user', 1))
                self.assertEqual(self.view()['ledger_version'], before['ledger_version'] + 2)
        changed = ledger.edit_item(self.sid, 'verified', '改为约束', kind='constraint', requires_human=False)
        self.assertEqual((changed['status'], changed['requires_human']), ('active', 0))
        self.assertIsNone(ledger.edit_item(self.sid, 'unknown', '目标'))
        ledger.archive_epoch(self.sid)
        self.assertIsNone(ledger.edit_item(self.sid, 'verified', '已归档目标'))

    def test_archive_keeps_history_and_discards_inflight_old_epoch_result(self):
        self.record('旧目标原话')
        ledger.upsert_item(self.sid, 'manual', 'north_star', '旧目标')
        started, release = threading.Event(), threading.Event()

        def distill(payload):
            if payload['epoch'] == 1:
                started.set()
                if not release.wait(3):
                    raise AssertionError('test did not release distiller')
                return distilled(distilled_item('old', 'north_star', '过时输出', 'pending'))
            return distilled(distilled_item('next', 'north_star', '新目标', 'pending'))

        ledger.schedule_distill(self.sid, distiller=distill)
        try:
            self.assertTrue(started.wait(3))
            archived = ledger.archive_epoch(self.sid)
            self.assertEqual(archived['epoch'], 2)
            self.assertFalse(archived['items'])
            self.assertFalse(archived['pending_messages'])
            self.assertEqual(archived['distilled_seq'], archived['last_raw_seq'])
            new = self.record('新目标原话')
        finally:
            release.set()
            result = self.catch_up(distill)
        self.assertEqual(result['distilled_seq'], new['seq'])
        self.assertEqual([item['text'] for item in result['items']], ['新目标'])
        self.assertIn('旧目标原话', Path(result['raw_index_path']).read_text())
        with closing(sqlite3.connect(self.root / 'goal-ledger.sqlite3')) as conn:
            self.assertEqual(conn.execute('SELECT text FROM goal_items ORDER BY epoch').fetchall(),
                             [('旧目标',), ('新目标',)])

    def test_single_agent_injection_dedup_and_compaction(self):
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid))
        self.record('首次记录的原话')
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid))
        self.catch_up(lambda _: distilled(
            distilled_item('goal', 'north_star', '最终目标', 'pending'),
            distilled_item('done', 'subtask', '旧子任务已处理完成', 'folded'),
        ))
        injected = ledger.consume_single_agent_injection(self.sid)
        self.assertIn('最终目标', injected)
        self.assertIn('另有 1 条', injected)
        self.assertNotIn('旧子任务已处理完成', injected)
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid))
        for text in ('第一条补充原话', '第二条补充原话', '第三条补充原话'):
            self.record(text)
            self.assertIsNone(ledger.consume_single_agent_injection(self.sid))
        ledger.edit_item(self.sid, 'goal', '人工修订的最终目标')
        self.assertIn('人工修订的最终目标', ledger.consume_single_agent_injection(self.sid))
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid))
        for options in ({'compaction_marker': '1'}, {'force': True}, {'compaction_marker': '2'}):
            block = ledger.consume_single_agent_injection(self.sid, **options)
            self.assertIn(self.view()['raw_index_path'], block)
            for text in ('人工修订的最终目标', '旧子任务已处理完成',
                         '第一条补充原话', '第二条补充原话', '第三条补充原话'):
                self.assertIn(text, block)
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid, compaction_marker='2'))

    def test_distillation_without_card_changes_does_not_inject(self):
        self.record('只说明本轮背景，不新增目标')
        state = self.catch_up(lambda _: distilled())
        self.assertEqual(state['distilled_seq'], state['last_raw_seq'])
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid))

    def test_existing_storage_migrates_card_versions_without_echoing_raw_only_sessions(self):
        ledger.add_item(self.sid, 'north_star', '旧库已有目标')
        ledger.record_user_message('raw-only', '旧库尚未入账的原话')
        with closing(sqlite3.connect(self.root / 'goal-ledger.sqlite3')) as conn, conn:
            conn.execute('ALTER TABLE goal_sessions DROP COLUMN card_version')
            conn.execute('ALTER TABLE goal_sessions DROP COLUMN last_injected_card_version')
            conn.execute('ALTER TABLE goal_sessions ADD COLUMN last_injected_version INTEGER NOT NULL DEFAULT 0')
            conn.execute('ALTER TABLE goal_sessions ADD COLUMN last_injected_raw_seq INTEGER NOT NULL DEFAULT 0')
        # Reopen the simulated legacy database with a cold schema cache.
        ledger.close_pool(self.root)
        self.assertIsNone(ledger.consume_single_agent_injection('raw-only'))
        self.assertIn('旧库已有目标', ledger.consume_single_agent_injection(self.sid))
        self.assertIsNone(ledger.consume_single_agent_injection(self.sid))
        forced = ledger.consume_single_agent_injection('raw-only', force=True)
        self.assertIn('旧库尚未入账的原话', forced)

    def test_version_invalidation_preserves_evidence_and_user_ownership(self):
        ledger.upsert_item(self.sid, 'north', 'north_star', '可核销目标', status='passed',
                           evidence='定向测试通过', verified_tree_sha='v1', requires_human=True)
        block = ledger.format_prompt_block(self.sid)
        for text in ('需人工验收', '定向测试通过', '验证版本：v1'):
            self.assertIn(text, block)
        ledger.upsert_item(self.sid, 'waived', 'north_star', '已豁免目标', status='waived')
        self.assertEqual(ledger.mark_passed_items_stale(self.sid, 'v1'), 0)
        self.assertEqual(ledger.mark_passed_items_stale(self.sid, 'v2'), 1)
        self.assertEqual(ledger.mark_passed_items_stale(self.sid, 'v2'), 0)
        item, waived = self.view()['items']
        self.assertEqual((item['status'], item['source'], item['evidence']),
                         ('stale', 'user', '定向测试通过'))
        self.assertEqual(waived['status'], 'waived')

    def test_migration_is_readonly_lazy_and_once_per_session(self):
        legacy = self.root / 'teams.sqlite3'
        with closing(sqlite3.connect(legacy)) as conn, conn:
            conn.execute('''CREATE TABLE team_acceptance_items(
                id INTEGER PRIMARY KEY, root_session_id TEXT, item_key TEXT, text TEXT,
                status TEXT, requires_human INTEGER, evidence TEXT, source TEXT)''')
            conn.executemany('INSERT INTO team_acceptance_items VALUES (?, ?, ?, ?, ?, ?, ?, ?)', [
                (1, self.sid, 'legacy', '旧验收标准', 'passed', 1, '上一版通过', 'user'),
                (2, 'other', 'other', '另一会话', 'pending', 0, '', 'user'),
            ])
        before = legacy.read_bytes()
        self.assertFalse(ledger.get_session_ledger(self.sid, migrate_legacy=False)['items'])
        item, = self.view()['items']
        self.assertEqual(tuple(item[k] for k in ('item_key', 'text', 'status', 'requires_human', 'evidence')),
                         ('legacy', '旧验收标准', 'passed', 1, '上一版通过'))
        self.assertEqual(self.view()['items'], [item])
        self.assertEqual(legacy.read_bytes(), before)
        self.assertEqual(ledger.mark_passed_items_stale(self.sid, 'new-version'), 1)
        ledger.archive_epoch(self.sid)
        self.assertFalse(self.view()['items'])

    def test_records_clean_user_words_in_sqlite_and_raw_index(self):
        original = '修复登录超时'
        for attachment in (
            '<tower-async-watch-status>机器快照</tower-async-watch-status>',
            '<tower-async-watch-status>截断快照',
            '<tower-async-watch-paused>暂停快照',
        ):
            self.assertTrue(self.record(f'{original}\n{attachment}')['substantive'])
            self.assertFalse(self.record(attachment)['substantive'])
        state = self.view()
        self.assertEqual([row['text'] for row in state['pending_messages']], [original] * 3)
        self.assertNotIn('tower-async-watch', Path(state['raw_index_path']).read_text())
        with closing(sqlite3.connect(self.root / 'goal-ledger.sqlite3')) as conn:
            self.assertEqual(conn.execute('SELECT text FROM goal_raw_messages ORDER BY seq').fetchall(),
                             [(original,), ('',)] * 3)

    def _seed_legacy_goals(self):
        payload = '{"external_ids":["job"],"artifact_paths":["result"]}'
        items = [
            ('trigger', '查询外部作业', 'system', 1),
            ('meta', '归档测试结果', 'system', 2),
            ('json', payload, 'system', 0),
            ('business', '验收登录流程', 'system', 0),
            ('manual', payload, 'user', 1),
            ('manual-legacy', payload, 'user', 1),
        ]
        database = self.root / 'teams.sqlite3'
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute('''CREATE TABLE team_acceptance_items(
                id INTEGER PRIMARY KEY, root_session_id TEXT, item_key TEXT, text TEXT,
                status TEXT, source TEXT, updated_by TEXT, origin_turn_seq INTEGER)''')
            conn.execute('''CREATE TABLE team_ledger(
                seq INTEGER PRIMARY KEY, root_session_id TEXT, entry_kind TEXT, text TEXT, meta_json TEXT)''')
            conn.executemany('INSERT INTO team_ledger VALUES (?, ?, ?, ?, ?)', [
                (1, self.sid, 'system_trigger', '旧系统回合', '{}'),
                (2, self.sid, 'user', '旧守望回合', '{"request_id":"schedule_srun_1"}'),
            ])
            conn.executemany(
                """INSERT INTO team_acceptance_items VALUES (NULL, ?, ?, ?, 'passed', 'user', ?, ?)""",
                [(self.sid, *item) for item in items],
            )
        return database, items

    def test_fresh_migration_filters_system_goals_and_only_locks_manual_goals(self):
        legacy, _ = self._seed_legacy_goals()
        before = legacy.read_bytes()
        self.assertEqual(
            [(item['item_key'], item['source'], item['status']) for item in self.view()['items']],
            [('business', 'legacy', 'passed'), ('manual', 'user', 'passed'), ('manual-legacy', 'user', 'passed')],
        )
        self.assertEqual(legacy.read_bytes(), before)

    def test_repairs_legacy_items_once_and_preserves_human_rows(self):
        legacy, items = self._seed_legacy_goals()
        before = legacy.read_bytes()
        db = self.root / 'goal-ledger.sqlite3'
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript(ledger._SCHEMA)
            conn.execute('INSERT INTO goal_sessions(session_id, ledger_version, card_version) VALUES (?, 5, 8)',
                         (self.sid,))
            conn.executemany(
                """INSERT INTO goal_items(session_id, item_key, text, updated_by, source, origin_raw_seq,
                                           kind, status, evidence, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'north_star', 'passed', '旧验收证据', 1, 2)""",
                [(self.sid, key, text, 'system' if key == 'manual-legacy' else editor, 'user', 0)
                 for key, text, editor, _ in items]
                + [(self.sid, 'orphan-payload', '<tower-async-watch-status>快照', 'system', 'legacy', 0),
                   (self.sid, 'manual-local', '<tower-schedule-run>人工记录', 'user', 'user', 0),
                   (self.sid, 'newer', '<tower-schedule-run>新来源', 'system', 'user', 9),
                   (self.sid, 'unknown', '无法溯源的业务目标', 'system', 'user', 0)],
            )
            conn.row_factory = sqlite3.Row
            old_items = {row['item_key']: dict(row) for row in conn.execute('SELECT * FROM goal_items')}
        state = self.view()
        self.assertEqual(state['ledger_version'], 6)
        kept = {row['item_key']: row for row in state['items']}
        self.assertEqual(set(kept), {'business', 'manual', 'manual-legacy', 'manual-local', 'newer', 'unknown'})
        for key in kept:
            expected = old_items[key]
            if key == 'business':
                expected = dict(expected, source='legacy')
            self.assertEqual(kept[key], expected)
        self.assertEqual(self.view(), state)
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT card_version FROM goal_sessions').fetchone()[0], 9)
        self.assertEqual(legacy.read_bytes(), before)

    def test_company_channel_failure_never_executes_personal_model(self):
        self.record('公司会话中的用户原话')
        cfg = {'channel_policy': {'mode': 'company_only'}}
        target = {'host': 'codex', 'model': 'gpt-6.2-sol', 'harness': 'cli'}
        with (patch.object(ledger, '_default_distill', wraps=ledger._default_distill),
              patch.object(final_gate, '_codex_cli_available', return_value=False),
              patch.object(final_gate, '_run_process') as process):
            result = self.catch_up(team_cfg=cfg)
            self.assertEqual(result['distill_status'], 'failed')
            with patch.object(final_gate, 'resolve_gate_target', return_value=target) as resolve:
                result = self.catch_up(team_cfg=cfg)
                resolve.assert_called_once_with(cfg, None)
            process.assert_not_called()
        self.assertEqual(result['distill_status'], 'failed')
        self.assertEqual(result['distilled_seq'], 0)
        self.assertEqual(result['pending_messages'][0]['text'], '公司会话中的用户原话')

    def test_persisted_company_policy_overrides_personal_config(self):
        self.record('不能交给个人模型的原话')
        cfg = {'channel_policy': {'mode': 'company_only'}}
        with (patch.object(teams, 'get_team_session', return_value={'config': cfg}),
              patch.object(final_gate, '_codex_cli_available', return_value=False),
              patch.object(final_gate, 'run_readonly_structured_call') as call):
            result = self.catch_up(team_cfg={'final_gate': {'host': 'claude'}})
            call.assert_not_called()
        self.assertEqual(result['distill_status'], 'failed')
        self.assertTrue(result['pending_messages'])

    def test_lazy_distill_thresholds_by_messages_or_characters(self):
        for policy, source, min_messages, min_chars in (
            ('team', 'team', 3, 1000),
            ('single_agent', 'board', 6, 2400),
        ):
            with self.subTest(policy=policy), patch.object(ledger, 'schedule_distill') as schedule:
                self.sid = policy + '-messages'
                for index in range(1, min_messages):
                    self.record(f'请完整核对本轮要求 {index}', source=source, trigger_distill='lazy')
                    schedule.assert_not_called()
                self.record('请完整核对最后一轮要求', source=source, trigger_distill='lazy')
                self.assertEqual(schedule.call_count, 1)
                self.assertEqual(schedule.call_args.kwargs['debounce'], 12.0)

                schedule.reset_mock()
                self.sid = policy + '-chars'
                self.record('目标' + '甲' * (min_chars - 3), trigger_distill='lazy', distill_policy=policy)
                schedule.assert_not_called()
                self.sid = policy + '-chars-exact'
                self.record('目标' + '甲' * (min_chars - 2), trigger_distill='lazy', distill_policy=policy)
                self.assertEqual(schedule.call_count, 1)

    def test_lazy_distill_merges_and_urgent_request_wakes_job(self):
        distill = Mock(return_value=distilled())
        for index in range(3):
            self.record(f'请核对完整约束 {index}', source='team', trigger_distill='lazy', distiller=distill)
        key = (self.root.resolve(), self.sid)
        with ledger._lock:
            job = ledger._jobs[key]
            first_deadline = job['ready_at']
            self.record('必须保留追加原话', source='team', trigger_distill='lazy', distiller=distill)
            self.assertIs(ledger._jobs[key], job)
            self.assertGreater(job['ready_at'], first_deadline)
            self.assertEqual(self.view()['distill_status'], 'idle')
            distill.assert_not_called()
            self.assertFalse(ledger.schedule_distill(self.sid, distiller=distill, debounce=0.0))
            self.assertEqual(job['ready_at'], 0.0)
        self.assertTrue(job['done'].wait(2))
        distill.assert_called_once()
        self.assertFalse(self.view()['pending_messages'])

    def test_archive_and_catch_up_wake_debounced_jobs(self):
        distill = Mock(return_value=distilled())
        self.record('准备归档的用户原话')
        self.assertTrue(ledger.schedule_distill(self.sid, distiller=distill, debounce=12))
        job = ledger._jobs[(self.root.resolve(), self.sid)]
        archived = ledger.archive_epoch(self.sid)
        self.assertTrue(job['done'].wait(2))
        distill.assert_not_called()
        self.assertFalse(archived['pending_messages'])
        self.record('新目标中仍待整理的原话')
        self.assertTrue(ledger.schedule_distill(self.sid, distiller=distill, debounce=12))
        self.assertFalse(self.catch_up()['pending_messages'])
        distill.assert_called_once()

    def test_compaction_triggers_only_for_new_marker_with_pending_messages(self):
        with patch.object(ledger, 'schedule_distill') as schedule:
            ledger.consume_single_agent_injection(self.sid, compaction_marker='empty',
                                                  trigger_on_compaction=True)
            schedule.assert_not_called()
            self.record('压缩前保留的完整要求')
            options = dict(compaction_marker='next', trigger_on_compaction=True, cwd=self.root)
            self.assertIn('压缩前保留的完整要求', ledger.consume_single_agent_injection(self.sid, **options))
            ledger.consume_single_agent_injection(self.sid, **options)
            schedule.assert_called_once_with(self.sid, data_dir=self.root.resolve(),
                                             cwd=self.root, debounce=0.0)

    def test_distill_target_decouples_personal_routes_and_preserves_company_policy(self):
        antigravity = {'final_gate': {'host': 'antigravity'}}
        codex = {'final_gate': {'host': 'codex'}}
        claude = {'final_gate': {'host': 'claude'}}
        company = dict(antigravity, channel_policy={'mode': 'company_only'})
        from tatai.hosts.antigravity import app
        with (patch.object(final_gate, 'resolve_gate_target', side_effect=lambda cfg, _: cfg['final_gate']) as resolve,
              patch.object(final_gate, '_codex_cli_available', return_value=True) as has_codex,
              patch.object(final_gate.claude_launch, 'resolve_claude', return_value='/bin/claude'),
              patch.object(final_gate.claude_launch, 'is_trusted', return_value=True) as trusted,
              patch.object(final_gate.claude_launch, 'auto_trust_folder', return_value=False),
              patch.object(app, 'direct_bridge_available', return_value=True) as has_app):
            ledger.resolve_distill_target(company, self.root)
            resolve.assert_called_once_with(company, self.root)
            has_codex.assert_not_called()
            self.assertEqual(ledger.resolve_distill_target(antigravity, self.root), codex['final_gate'])
            explicit = {'final_gate': {'host': 'codex', 'model': 'configured'}}
            self.assertEqual(ledger.resolve_distill_target(explicit, self.root), explicit['final_gate'])
            has_codex.return_value = False
            self.assertEqual(ledger.resolve_distill_target(antigravity, self.root), claude['final_gate'])
            trusted.return_value = False
            self.assertEqual(ledger.resolve_distill_target(codex, self.root), antigravity['final_gate'])
            has_app.return_value = False
            self.assertEqual(ledger.resolve_distill_target(codex, self.root), codex['final_gate'])

    def test_default_distiller_uses_background_call(self):
        self.record('进入后台蒸馏', assistant_context='用于解析当前指代')
        target = {'host': 'antigravity'}
        distill = Mock(return_value=distilled())
        with (patch.object(final_gate, 'resolve_gate_target', return_value=target),
              patch.object(final_gate, 'run_readonly_structured_call', distill)):
            result = self.catch_up()
        self.assertFalse(result['pending_messages'])
        args, kwargs = distill.call_args
        self.assertIs(args[0], target)
        self.assertIn('用于解析当前指代', args[2])
        self.assertIn('移除某个机制、功能或全局规则，须记为 active 约束', args[2])
        self.assertIn('仅限本轮的回答格式或一次性提问归入 subtasks', args[2])
        self.assertIs(kwargs['output_schema'], ledger.DISTILL_SCHEMA)
        self.assertEqual(kwargs['lane'], getattr(concurrency, 'LANE_BACKGROUND', concurrency.LANE_WORKER))
        self.assertEqual(kwargs['timeout'], 45)
        self.assertEqual(kwargs['app_reuse_key'], (self.sid, 1, '', ''))
        self.assertIn('只读', kwargs['app_preamble'])

    def test_index_recovers_after_interrupted_append_and_sanitizes_session_ids(self):
        self.sid = '../unsafe/path'
        first = self.record('原始正文必须逐字保留')
        path = Path(self.view()['raw_index_path'])
        self.assertEqual(path.parent, self.root.resolve() / 'goal-raw')
        self.assertRegex(path.stem, r'^[A-Za-z0-9_.-]+$')
        with path.open('ab') as index:
            index.write(b'partial write')
            index.flush()
            os.fsync(index.fileno())
        self.record('下一条正文')
        contents = path.read_text()
        self.assertNotIn('partial write', contents)
        self.assertEqual(contents.count(f"发言 {first['seq']} "), 1)
        self.assertIn('下一条正文', contents)

    def test_index_append_can_be_retried_after_sqlite_commit(self):
        with patch.object(ledger, '_sync_raw_index', side_effect=OSError('disk unavailable')):
            with self.assertRaises(OSError):
                self.record('提交后的原话不能丢', request_id='recover')
        retried = self.record('提交后的原话不能丢', request_id='recover')
        self.assertFalse(retried['inserted'])
        self.assertEqual(self.view()['pending_messages'][0]['seq'], retried['seq'])
        self.assertEqual(Path(self.view()['raw_index_path']).read_text().count('提交后的原话不能丢'), 1)


if __name__ == '__main__':
    unittest.main()
