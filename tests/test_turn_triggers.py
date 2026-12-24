"""Storage, historical projection and turn-boundary tests for automatic inputs."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import dispatch, goal_ledger, schedule_store, team_orchestrator, teams, transcripts, turn_triggers as triggers
from tatai.core.prompts import clean_automatic_title, presented_prompt
from tatai.core.turn_metrics import attach_turn_metrics
from tatai.storage import db
from tatai.storage.conn_pool import close_pooled_connections


SCHEDULE_MARKER = (
    '<tower-schedule-run job_id="sched_0123456789ab" run_id="run_1">\n'
    '此回合由 Tower 定时任务触发。\n</tower-schedule-run>'
)
WATCH_CONTEXT = {
    'external_ids': ['query-42'], 'artifact_paths': ['/example/result.csv'],
    'remaining_wakeups': 0, 'watch_trigger': 'ready', 'observe_verdict': 'fallback_wake',
}
WATCH_MARKER = (
    '<tower-async-watch>\n请沿用已提交的作业，严禁重复提交。\n'
    + json.dumps(WATCH_CONTEXT, ensure_ascii=False, indent=2) + '\n</tower-async-watch>'
)


class TurnTriggerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)

    def project(self, *messages):
        return triggers.project_system_trigger_messages(None, 'session-a', list(messages), data_dir=self.data)

    def test_async_watch_trigger_uses_only_saved_controller_state(self):
        context = {'team_controller_role_id': 'untrusted', 'team_escalated_to_coordinator': True}
        args = {'prompt': '继续原任务', 'context': context}
        legacy = triggers.build_async_watch_trigger({}, {}, **args)
        self.assertNotIn('team_controller_role_id', legacy)
        self.assertNotIn('team_escalated_to_coordinator', legacy)
        self.assertEqual(
            triggers.build_async_watch_trigger({'watch_meta': {'team_controller_role_id': ' '}}, {}, **args),
            legacy,
        )
        for role, escalated in (('2-2', False), ('3-1', True)):
            with self.subTest(role=role):
                state = {'team_controller_role_id': role, 'team_escalated_to_coordinator': escalated}
                trigger = triggers.build_async_watch_trigger({'watch_meta': state}, {}, **args)
                self.assertEqual(trigger, {**legacy, **state})

    def test_trigger_lookup_errors_preserve_transcript_and_legacy_projection(self):
        manual = {'role': 'user', 'request_id': 'manual-existing', 'text': '真实追问'}
        legacy = {'role': 'user', 'text': '继续原任务\n\n' + WATCH_MARKER}
        for error in (
            sqlite3.OperationalError('disk I/O error'),
            sqlite3.OperationalError('attempt to write a readonly database'),
            sqlite3.OperationalError('unable to open database file'),
            sqlite3.OperationalError('no such table: turn_triggers'),
            PermissionError('read-only filesystem'),
        ):
            with self.subTest(error=error), patch.object(db, 'open_db', side_effect=error) as read:
                self.assertEqual(triggers.load_session_triggers('session-a', data_dir=self.data), {})
                first, event = self.project(manual, legacy)
                self.assertEqual(first, manual)
                self.assertEqual(event['kind'], 'system_trigger')
                self.assertTrue(all(call.kwargs['readonly'] for call in read.call_args_list))
        self.assertFalse(db.db_exists(self.data))

    def test_schedule_lookup_on_disk_errors_and_incomplete_schema(self):
        database = self.data / 'schedules.sqlite3'
        with closing(sqlite3.connect(database)) as conn:
            conn.execute('PRAGMA user_version=2')
        self.assertEqual(schedule_store.list_runs_with_jobs_for_session('session-a', data_dir=self.data), [])
        close_pooled_connections(database)
        for error in (
            sqlite3.OperationalError('disk I/O error'),
            sqlite3.OperationalError('attempt to write a readonly database'),
            sqlite3.OperationalError('unable to open database file'),
            PermissionError('read-only filesystem'),
        ):
            with self.subTest(error=error), patch.object(sqlite3, 'connect', side_effect=error) as connect:
                self.assertEqual(schedule_store.list_runs_with_jobs_for_session('session-a', data_dir=self.data), [])
                self.assertEqual([call.args[0].split('?')[1] for call in connect.call_args_list],
                                 ['mode=ro', 'mode=ro&immutable=1'])

    def test_storage_read_write_bind_and_retry(self):
        pending = triggers.build_workflow_trigger(display_text='继续验收')
        scoped = triggers.build_workflow_trigger(display_text='新验收节点')
        load = triggers.load_session_triggers
        revision = triggers.trigger_write_rev()
        self.assertEqual(load('session-a', data_dir=self.data), {})
        self.assertFalse(db.db_exists(self.data))
        self.assertFalse(triggers.bind_turn_trigger_session('launch-1', 'session-a', data_dir=self.data))
        triggers.record_turn_trigger('', 'launch-1', pending, created_at=1, data_dir=self.data)
        self.assertGreater(triggers.trigger_write_rev(), revision)
        self.assertEqual(load('session-a', ['launch-1'], data_dir=self.data), {'launch-1': pending})
        self.assertEqual(load('session-a', data_dir=self.data), {})
        self.assertTrue(triggers.bind_turn_trigger_session('launch-1', 'session-a', data_dir=self.data))
        self.assertFalse(triggers.bind_turn_trigger_session('launch-1', 'session-a', data_dir=self.data))
        triggers.record_turn_trigger('', 'launch-1', pending, data_dir=self.data)
        self.assertEqual(load('session-b', ['launch-1'], data_dir=self.data), {})
        self.assertEqual(load('session-a', data_dir=self.data), {'launch-1': pending})
        self.assertEqual(load('session-a', [], data_dir=self.data), {})

        triggers.record_turn_trigger('', 'launch-2', pending, data_dir=self.data)
        triggers.record_turn_trigger('session-a', 'launch-2', scoped, data_dir=self.data)
        self.assertEqual(load('session-a', ['launch-2'], data_dir=self.data), {'launch-2': scoped})
        self.assertTrue(triggers.bind_turn_trigger_session('launch-2', 'session-a', data_dir=self.data))
        self.assertEqual(load('session-a', ['launch-2'], data_dir=self.data), {'launch-2': scoped})
        with db.open_db(self.data, readonly=True) as conn:
            self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0], 4)
            indexes = {row['name'] for row in conn.execute('PRAGMA index_list(turn_triggers)')}
            self.assertTrue({'idx_turn_triggers_request', 'idx_turn_triggers_created'} <= indexes)
            created_at, = conn.execute("SELECT created_at FROM turn_triggers WHERE request_id = 'launch-1'").fetchone()
            self.assertEqual(created_at, 1)

    def test_builders_normalize_all_seven_trigger_types(self):
        watch = triggers.build_async_watch_trigger(
            {'job_id': 'job', 'name': '守望'}, {'run_id': 'run'},
            prompt='继续分析\n\n' + WATCH_MARKER, context=WATCH_CONTEXT,
        )
        schedule = triggers.build_schedule_trigger({'name': '日报'}, {}, prompt=' 更新日报\n\n核对数据 ')
        new = triggers.build_schedule_trigger({'name': '日报'}, {}, prompt='更新日报\n\n核对数据', is_new_session=True)
        deploy = triggers.build_post_deploy_continue_trigger({
            'batch_seq': 3, 'batch_state': 'deployed', 'outcome': 'success',
            'post_deploy_commit': 'head', 'receipt': ['服务健康'],
        })
        rejected = triggers.build_deploy_handoff_rejected_trigger({
            'reason': 'already_deployed', 'message': '目标分支的当前提交已部署，本轮没有执行上线',
        }, prompt='不要等待部署回执')
        workflow = triggers.build_workflow_trigger(
            display_text='核对流程\n生成结论', prompt='完整指令', source='larkai_workflow', node_key='verify', stage_mode='write',
        )
        gate = triggers.build_gate_rework_trigger({'round': 2, 'hard_issues': ['回归遗漏']}, prompt='返修', note=' 先跑回归 ')
        review = triggers.build_async_review_fix_trigger({'alert_id': 'alert', 'findings': [{}]}, prompt='修复')
        self.assertEqual({item['kind'] for item in (watch, schedule, new, deploy, rejected, workflow, gate, review)},
                         triggers.TRIGGER_KINDS)
        self.assertEqual(rejected['reason'], 'already_deployed')
        self.assertEqual(rejected['summary'], 'Tower 发布交接被拒绝')
        self.assertEqual(rejected['details'], [{'label': '原因', 'value': '目标分支的当前提交已部署，本轮没有执行上线'}])
        self.assertEqual(watch['summary'], 'query-42 · 状态变更 · 剩余唤醒 0 次')
        self.assertIn('严禁重复提交', watch['prompt'])
        self.assertNotIn('<tower-async-watch>', watch['prompt'])
        self.assertEqual(watch['raw_context'], WATCH_CONTEXT)
        self.assertEqual(schedule['prompt'], ' 更新日报\n\n核对数据 ')
        self.assertFalse(schedule['show_preview'])
        self.assertTrue(new['show_preview'])
        self.assertEqual(new['summary'], '日报 · 更新日报')
        self.assertEqual(deploy['post_deploy_commit'], 'head')
        self.assertEqual(deploy['receipt'], ['服务健康'])
        self.assertEqual(workflow['summary'], '核对流程 生成结论')
        self.assertEqual(workflow['node_key'], 'verify')
        self.assertEqual(gate['user_note'], '先跑回归')
        self.assertIn('第 2 轮 · 1 项问题', gate['summary'])
        self.assertEqual(review['issue_count'], 1)
        normalized = triggers.build_trigger_payload(
            'workflow', summary=None, label=12, prompt=None, details=[
                None, {'label': '输出', 'value': ''}, {'label': '', 'value': 'abc'},
                {'label': '退出码', 'value': 0},
            ],
        )
        self.assertEqual(normalized['summary'], triggers.TRIGGER_LABELS['workflow'])
        self.assertEqual(normalized['details'], [{'label': '退出码', 'value': '0'}])
        with self.assertRaises(ValueError):
            triggers.build_trigger_payload('unknown', summary='')

    def test_request_id_prefers_the_recorded_trigger_and_preserves_the_raw_message(self):
        payload = triggers.build_workflow_trigger(display_text='流程节点', prompt='完整系统指令')
        triggers.record_turn_trigger('session-a', 'request-a', payload, data_dir=self.data)
        raw = {'role': 'user', 'text': WATCH_MARKER, 'timestamp': '2026-01-02T03:04:05Z', 'request_id': 'request-a'}
        other = {**raw, 'text': '人工回复', 'request_id': 'human-request'}
        assistant = {'role': 'assistant', 'text': '已完成'}
        projected, user, answer = self.project(raw, other, assistant)
        self.assertEqual(projected, {
            'role': 'event', 'kind': 'system_trigger', 'phase': 'event',
            'timestamp': raw['timestamp'], 'request_id': 'request-a', 'text': '流程节点', 'trigger': payload,
        })
        self.assertIs(user, other)
        self.assertIs(answer, assistant)
        self.assertEqual(raw['role'], 'user')
        self.assertTrue(triggers.has_potential_system_trigger([raw]))
        self.assertFalse(triggers.has_potential_system_trigger([projected, assistant]))

    def test_historical_schedule_join_uses_session_or_request_id_and_keeps_watch_snapshot(self):
        self.assertEqual(schedule_store.list_runs_with_jobs_for_session('session-a', data_dir=self.data), [])
        database = self.data / 'schedules.sqlite3'
        self.assertFalse(database.exists())
        database.touch()
        self.assertEqual(schedule_store.list_runs_with_jobs_for_session('session-a', data_dir=self.data), [])
        self.assertEqual(database.stat().st_size, 0)
        with patch.object(paths, 'DATA_DIR', self.data):
            job = schedule_store.create_job({
                'name': '旧异步守望', 'job_kind': 'async_watch', 'schedule_kind': 'once', 'delay_seconds': 60,
                'target_kind': 'session_followup', 'target_config': {'session_id': 'session-a', 'prompt': '继续原任务'},
                'created_by_session_id': 'session-a', 'watch_meta': {'external_ids': ['later-job']},
            })
            run = schedule_store.create_manual_run(job['job_id'])
            schedule_store.update_run(run['run_id'], target_session_id='native-session', request_id='schedule_run_abc')
        joined = schedule_store.list_runs_with_jobs_for_session(
            'session-a', ['schedule_run_abc'], data_dir=self.data,
        )
        self.assertEqual(len(joined), 1)
        self.assertEqual(joined[0]['job_id'], job['job_id'])
        self.assertEqual(joined[0]['target_config']['prompt'], '继续原任务')
        self.assertEqual(schedule_store.list_runs_with_jobs_for_session('native-session', data_dir=self.data), joined)
        with closing(sqlite3.connect(database)) as conn:
            self.assertEqual(conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0], 0)
        close_pooled_connections(database)
        real_connect = sqlite3.connect

        def readonly_fallback(target, *args, **kwargs):
            if str(target).endswith('?mode=ro'):
                raise sqlite3.OperationalError('attempt to write a readonly database')
            return real_connect(target, *args, **kwargs)

        with patch.object(sqlite3, 'connect', side_effect=readonly_fallback):
            self.assertEqual(schedule_store.list_runs_with_jobs_for_session('native-session', data_dir=self.data), joined)
        raw = {
            'role': 'user', 'request_id': 'schedule_run_abc', 'text': '继续原任务\n\n' + WATCH_MARKER + '\n\n' + SCHEDULE_MARKER,
        }
        event, = self.project(raw)
        trigger = event['trigger']
        self.assertEqual(trigger['run_id'], run['run_id'])
        self.assertEqual(trigger['job_id'], job['job_id'])
        self.assertEqual(trigger['raw_context']['external_ids'], ['query-42'])
        self.assertIn('严禁重复提交', trigger['prompt'])
        self.assertNotIn('<tower-schedule-run', trigger['prompt'])

    def test_legacy_envelopes_and_team_metadata(self):
        cases = (
            ('继续核对\n\n' + WATCH_MARKER + '\n\n' + SCHEDULE_MARKER, {}, 'async_watch'),
            ('整理周报\n\n' + SCHEDULE_MARKER, {}, 'schedule'),
            ('<tower-worktree-status>\n服务健康\n</tower-worktree-status>\n\nTower 发布终态回执已送达。请验收。',
             {}, 'post_deploy_continue'),
            ('Tower 发布终态回执已送达。请验收。', {}, 'post_deploy_continue'),
            ('Tower 发布终态回执 · 第 3 批 · deployed',
             {'internal_worktree_task': 'post_deploy_continue', 'batch_seq': 3}, 'post_deploy_continue'),
            ('执行节点', {'source': 'larkai_workflow', 'node_key': 'verify'}, 'workflow'),
            ('返修清单', {'gate_rework': True, 'from_gate_round': 2}, 'gate_rework'),
            ('修复清单', {'async_review_fix': True, 'alert_id': 'alert'}, 'async_review_fix'),
        )
        for text, team_meta, kind in cases:
            with self.subTest(kind=kind):
                event, = self.project({'role': 'user', 'text': text, 'team_meta': team_meta})
                self.assertEqual(event['trigger']['kind'], kind)
                self.assertFalse(triggers.is_human_user_message(event))

    def test_legacy_deploy_receipt_projects_without_existing_database(self):
        for text, request_id, seq, state in (
            ('请接着核对部署结果', 'worktree_post_deploy_oldbatch_session-a', None, None),
            ('Tower 发布终态回执 · 第 2 批 · settled', None, 2, 'settled'),
            ('Tower 发布终态回执｜第 24 批 | 已验证', None, 24, '已验证'),
            ('Tower 发布终态回执 第 12 批：deployed', None, 12, 'deployed'),
        ):
            with self.subTest(text=text):
                message = {'role': 'user', 'text': text, 'timestamp': 100}
                if request_id:
                    message['request_id'] = request_id
                event, = self.project(message)
                self.assertEqual((event['role'], event['kind']), ('event', 'system_trigger'))
                self.assertEqual(event['request_id'], request_id)
                self.assertEqual(event['timestamp'], 100)
                trigger = event['trigger']
                self.assertEqual(trigger['kind'], 'post_deploy_continue')
                self.assertEqual((trigger['batch_seq'], trigger['batch_state']), (seq, state))
                self.assertEqual(trigger['prompt'], text)
                if seq:
                    self.assertEqual(trigger['summary'], f'Tower 发布终态回执 · 第 {seq} 批 · {state}')
                    self.assertTrue(triggers.is_legacy_system_trigger_text(text))
                self.assertEqual(message['role'], 'user')
        self.assertFalse(db.db_exists(self.data))
        manual = {'role': 'user', 'text': 'Tower 发布终态回执是什么？'}
        self.assertEqual(self.project(manual), [manual])

    def test_manual_prompt_attachments_are_removed_and_do_not_trigger_projection(self):
        question = '继续帮我核对回执'
        status = '<tower-async-watch-status>\n{"active": []}\n</tower-async-watch-status>'
        paused = '<tower-async-watch-paused>\n{"paused": 1}\n</tower-async-watch-paused>'
        text = '<session-board-request>request-a</session-board-request>\n' + question + '\n\n' + status + '\n\n' + paused
        self.assertEqual(presented_prompt(text)[0], question)
        self.assertEqual(presented_prompt(text, keep_worktree_context=True)[0], question)
        self.assertEqual(presented_prompt(question + '\n\n' + WATCH_MARKER)[0], question + '\n\n' + WATCH_MARKER)
        self.assertEqual(presented_prompt(question + '\n\n' + SCHEDULE_MARKER)[0], question + '\n\n' + SCHEDULE_MARKER)
        for prompt in (text, '他回复「Tower 发布终态回执已送达。」是什么意思？',
                       '请解释这段示例\n\n```xml\n' + WATCH_MARKER + '\n```'):
            raw = {'role': 'user', 'text': prompt}
            self.assertIs(self.project(raw)[0], raw)
            self.assertTrue(triggers.is_human_user_message(raw))
        for title in (text, question + '\n\n' + WATCH_MARKER + '\n\n' + SCHEDULE_MARKER,
                      question + '\n\n<tower-async-watch-paus…', question + '\n\n<tower-schedule-run job_id="sche…',
                      question + '\n\n<tower-async-watch-status>\n{"active"…'):
            self.assertEqual(clean_automatic_title(title), question)

    def test_turn_boundary_and_human_speech_have_distinct_consumers(self):
        human = {'role': 'user', 'text': '人工起点', 'timestamp': 100}
        event = triggers.make_system_trigger_message(
            triggers.build_workflow_trigger(display_text='继续'), timestamp=110,
        )
        self.assertTrue(triggers.is_human_user_message(human))
        for message in (
            event, {**human, 'worktree_conflict_child': True}, {**human, 'worktree_deploy_child': True},
            {**human, 'kind': 'user_confirmation'}, {**human, 'team_meta': {'kind': 'user_confirmation'}},
        ):
            self.assertFalse(triggers.is_human_user_message(message))
            self.assertTrue(triggers.is_turn_boundary_message(message))
        self.assertFalse(triggers.is_turn_boundary_message({'role': 'event', 'kind': 'other'}))
        messages = [
            human, {'role': 'assistant', 'timestamp': 102, '_usage': {'total_tokens': 8}},
            event, {'role': 'assistant', 'timestamp': 115, '_usage': {'total_tokens': 13}},
        ]
        metrics, _ = attach_turn_metrics(messages)
        self.assertEqual(messages[1]['turn_metrics']['duration_ms'], 2000)
        self.assertEqual(messages[1]['turn_metrics']['tokens'], 8)
        self.assertEqual(metrics['duration_ms'], 5000)
        self.assertEqual(metrics['tokens'], 13)


class TriggerTranscriptIntegrationTests(unittest.TestCase):
    sid = '11111111-1111-4111-8111-111111111666'

    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.enterContext(patch.object(session_hosts, 'DB', self.data / 'host-state.sqlite3'))
        self.addCleanup(followup_outbox._bump_cache)
        self.addCleanup(teams._invalidate_cache)
        self.task = {
            'session_id': self.sid, 'native_session_id': self.sid, 'cwd': str(self.data),
            'status': 'completed', 'provider': 'codex', 'app_unread': True,
        }
        self.board = SimpleNamespace(
            lock=RLock(), sessions={self.sid: self.task}, followups={}, transcripts={}, rollout_paths={},
            record_followup_request=Mock(), bump_event_seq=Mock(),
        )

    def enable_team(self):
        self.task['is_team_root'] = True
        teams.enable_team_session(self.sid, {
            'id': 'trigger-test', 'mode': 'dynamic',
            'roles': [{'id': 'lead', 'mention': 'lead', 'host': 'codex'}],
        })

    def test_workflow_event_lands_single_model_outbox_by_exact_request(self):
        rid = 'workflow_single_exact'
        prompt = '完整工作流指令与内部状态'
        trigger = triggers.build_workflow_trigger(display_text='工作流推进', prompt=prompt)
        triggers.record_turn_trigger(self.sid, rid, trigger)
        row = followup_outbox.upsert(rid, self.sid, 'codex', prompt,
                                    workflow={'display_text': '工作流推进', 'read_only': False})
        self.assertTrue(row['system_trigger'])
        self.assertEqual(row['triggerKind'], 'workflow')
        human = followup_outbox.upsert('human_request', self.sid, 'codex', '人工追问')
        self.assertNotIn('system_trigger', human)
        self.assertNotIn('triggerKind', human)
        followup_outbox.reconcile(self.sid, [{'role': 'user', 'request_id': 'human_request', 'text': '人工追问'}])
        self.assertEqual(followup_outbox.reconcile(
            self.sid, [{'role': 'user', 'request_id': 'other_prompt', 'text': prompt}],
        ), 0)
        raw = {'messages': [{'role': 'user', 'request_id': rid, 'text': prompt}], 'revision': 1}
        with patch.object(session_hosts, 'owner', return_value={'provider': 'codex'}), \
                patch.object(transcripts, '_read_host_transcript', return_value=raw):
            result = transcripts.read_raw_host_transcript(self.board, self.sid)
        self.assertEqual(result['messages'], raw['messages'])
        self.assertEqual(followup_outbox.request_status(self.sid, rid), {'status': 'delivered', 'landed': True})
        self.assertFalse(followup_outbox.has_unlanded(self.sid))
        event, = transcripts.with_system_trigger_messages(self.board, self.sid, result)['messages']
        self.assertEqual((event['kind'], event['request_id']), ('system_trigger', rid))
        self.assertEqual(event['trigger']['prompt'], prompt)

    def test_system_event_text_does_not_land_unrelated_human_outbox(self):
        rid = 'human_pending_request'
        followup_outbox.upsert(rid, self.sid, 'codex', '继续检查')
        event = triggers.make_system_trigger_message(
            triggers.build_workflow_trigger(display_text='继续检查'), request_id='workflow_other')
        self.assertEqual(followup_outbox.count_matches([event], '继续检查', []), 0)
        self.assertEqual(followup_outbox.reconcile(self.sid, [event]), 0)
        self.assertTrue(followup_outbox.has_unlanded(self.sid))

    def test_trae_requests_are_correlated_without_ambiguous_turn_guessing(self):
        with closing(session_hosts.database()) as conn, conn:
            for rid, turn, prompt in (
                ('workflow_exact', 'turn-exact', '精确任务'),
                ('workflow_unique', 'turn-unique', '原始任务'),
                ('workflow_ambiguous_a', 'turn-ambiguous', '任务甲'),
                ('workflow_ambiguous_b', 'turn-ambiguous', '任务乙'),
            ):
                conn.execute('INSERT INTO trae_requests(request_id,session_id,prompt,digest,state,turn_id,created_at,updated_at) '
                             'VALUES(?,?,?,?,?,?,?,?)', (rid, self.sid, prompt, rid, 'completed', turn, 1, 1))
            for turn, text in (
                ('turn-tag', '<session-board-request>workflow_tagged</session-board-request>\n带标识任务\n\n'
                 '<tower-async-watch-status>{"external_ids":["query-42"]}</tower-async-watch-status>'),
                ('turn-exact', '精确任务'), ('turn-unique', '宿主清理后的任务'),
                ('turn-ambiguous', '未匹配任务'), ('turn-ambiguous', '任务乙'),
                ('turn-human', '普通 TRAE 文本\n保留换行'),
                ('turn-paused', '用户追问\n\n<tower-async-watch-paused>内部快照</tower-async-watch-paused>'),
            ):
                conn.execute('INSERT INTO trae_messages(session_id,turn_id,role,text,timestamp) VALUES(?,?,?,?,?)',
                             (self.sid, turn, 'user', text, 1))
            conn.commit()
        messages = session_hosts.transcript(self.sid)['messages']
        self.assertEqual([m.get('request_id') for m in messages], [
            'workflow_tagged', 'workflow_exact', 'workflow_unique', None, 'workflow_ambiguous_b', None, None])
        self.assertEqual(messages[0]['text'], '带标识任务')
        self.assertEqual(messages[-2]['text'], '普通 TRAE 文本\n保留换行')
        self.assertEqual(messages[-1]['text'], '用户追问')
        trigger = triggers.build_workflow_trigger(display_text='自动推进', prompt='完整任务')
        triggers.record_turn_trigger(self.sid, 'workflow_tagged', trigger)
        event = triggers.project_system_trigger_messages(self.board, self.sid, messages)[0]
        self.assertEqual((event['role'], event['kind'], event['request_id']),
                         ('event', 'system_trigger', 'workflow_tagged'))
        self.assertEqual(event['trigger']['prompt'], '完整任务')

    def test_team_trigger_uses_native_ledger_and_preserves_human_goal_and_full_dispatch_prompt(self):
        self.enable_team()
        human_goal = '核对原作业和产物'
        teams.update_team_state(self.sid, last_user_prompt=human_goal, manual_stop_active=True)
        teams.append_ledger_entry(self.sid, 'user', human_goal)
        prompt = '继续原任务\n\n' + WATCH_MARKER + '\n\n' + SCHEDULE_MARKER
        trigger = triggers.build_async_watch_trigger({}, {}, prompt='继续原任务', context=WATCH_CONTEXT)
        rid = 'schedule_run_team'
        orch = team_orchestrator
        with (
            patch.object(orch.threading, 'Thread') as thread,
            patch.object(orch, '_run_dynamic_flow', return_value='completed') as run,
            patch.object(orch, '_notify_completed_turn_archive'),
            patch.object(orch, '_dispatch_next_team_followup'),
        ):
            orch.start_team_turn(self.board, self.sid, prompt=prompt, request_id=rid, system_trigger=trigger)
            state = teams.get_team_session(self.sid)['state']
            entry = teams.list_ledger_entries(self.sid)[-1]
            self.assertEqual(entry['entry_kind'], 'system_trigger')
            self.assertEqual(entry['meta'], {'request_id': rid, 'trigger': trigger})
            self.assertEqual(state['turn_start_seq'], entry['seq'])
            self.assertEqual(state['last_user_prompt'], human_goal)
            self.board.record_followup_request.assert_called_once_with(self.sid, rid)
            self.assertTrue(self.board.followups[self.sid]['suppress_outbox'])
            self.assertEqual(self.board.followups[self.sid]['original_prompt'], human_goal)
            self.assertTrue(self.task['app_unread'])
            self.assertFalse(followup_outbox.has_request(self.sid, rid))
            self.assertEqual(goal_ledger.get_session_ledger(self.sid)['last_raw_seq'], 0)
            self.assertTrue(state['manual_stop_active'])
            self.assertIsNone(state['post_stop_turn'])
            result = transcripts.read_transcript(self.board, self.sid)
            self.assertEqual(result['messages'][-1], triggers.make_system_trigger_message(
                trigger, timestamp=result['messages'][-1]['timestamp'], request_id=rid,
            ))
            thread.call_args.kwargs['target']()
        dispatch_prompt = run.call_args.args[4]
        self.assertTrue(dispatch_prompt.startswith(prompt + '\n\n'))
        self.assertIn('用户主视图只直接看到本轮最终回复', dispatch_prompt)

    def test_scheduled_team_launch_seeds_a_clean_goal_without_recording_human_input(self):
        self.enable_team()
        clean = '统计观测数据并逐项核对'
        trigger = triggers.build_schedule_trigger({'name': '观测日报'}, {}, prompt=clean, is_new_session=True)
        orch = team_orchestrator
        self.addCleanup(orch._active_runs.pop, self.sid, None)
        self.addCleanup(orch._active_stop_events.pop, self.sid, None)
        with patch.object(orch.threading, 'Thread'):
            orch.start_team_turn(self.board, self.sid, prompt=clean + '\n\n' + SCHEDULE_MARKER, system_trigger=trigger)
        self.assertEqual(teams.get_team_session(self.sid)['state']['last_user_prompt'], clean)
        ledger = goal_ledger.get_session_ledger(self.sid)
        self.assertEqual(ledger['last_raw_seq'], 0)
        self.assertEqual(ledger['items'], [])

    def test_structured_workflow_retains_durable_receipt_without_an_optimistic_message(self):
        self.enable_team()
        trigger = triggers.build_workflow_trigger(display_text='调度节点', prompt='执行节点')
        rid = 'workflow_team_trigger'
        orch = team_orchestrator
        with (
            patch.object(orch.threading, 'Thread') as thread,
            patch.object(orch, '_run_dynamic_flow', side_effect=RuntimeError('节点执行失败')),
            patch.object(orch, '_dispatch_next_team_followup'),
        ):
            orch.start_team_turn(
                self.board, self.sid, prompt=trigger['prompt'], display_text=trigger['summary'],
                system_trigger=trigger, request_id=rid, user_meta={'request_id': 'external-request'},
            )
            self.assertEqual(followup_outbox.request_session(rid), self.sid)
            self.assertEqual(followup_outbox.request_status(self.sid, rid), {'status': 'delivered', 'landed': True})
            self.assertFalse(followup_outbox.has_unlanded(self.sid))
            event, = team_orchestrator.read_team_transcript(self.board, self.sid)['messages']
            self.assertEqual((event['request_id'], event['kind']), (rid, 'system_trigger'))
            thread.call_args.kwargs['target']()
        self.assertEqual(followup_outbox.request_status(self.sid, rid), {'status': 'failed', 'landed': True})

    def test_system_trigger_separates_pipeline_turns_and_cannot_inherit_a_human_role_mention(self):
        reply = {'entry_kind': 'role_reply', 'role_id': 'coder', 'text': '本轮完成'}
        event = {'entry_kind': 'system_trigger', 'text': '@coder 自动触发'}
        human = {'entry_kind': 'user', 'text': '@coder 处理用户任务'}
        later = {'entry_kind': 'handoff', 'role_id': 'lead'}
        resolve = team_orchestrator._resolve_reply_intermediate
        self.assertFalse(resolve([human, reply, event, later], 1, reply, {'mode': 'pipeline'})[0])
        self.assertFalse(resolve([human, reply], 1, reply, {'mode': 'dynamic'})[0])
        self.assertTrue(resolve([human, event, reply], 2, reply, {'mode': 'dynamic'})[0])

    def test_team_history_projects_request_linked_schedule_and_legacy_metadata(self):
        self.enable_team()
        job = schedule_store.create_job({
            'name': '旧定时任务', 'schedule_kind': 'once', 'delay_seconds': 60, 'target_kind': 'session_followup',
            'target_config': {'session_id': self.sid, 'prompt': '更新报告'},
        })
        run = schedule_store.create_manual_run(job['job_id'])
        schedule_store.update_run(run['run_id'], target_session_id=self.sid, request_id='schedule_run_old')
        for text, meta in (
            ('更新报告', {'request_id': 'schedule_run_old'}),
            ('按清单返修', {'gate_rework': True, 'from_gate_round': 2, 'user_note': '先查失败用例'}),
            ('<tower-worktree-status>\n健康检查通过\n</tower-worktree-status>\n\nTower 发布终态回执已送达。请复测。',
             {'internal_worktree_task': 'post_deploy_continue', 'batch_seq': 7, 'batch_state': 'deployed'}),
        ):
            teams.append_ledger_entry(self.sid, 'user', text, meta=meta)
        bare = team_orchestrator.read_team_transcript(self.board, self.sid, project_triggers=False)
        result = transcripts.read_transcript(self.board, self.sid)
        self.assertEqual(result, team_orchestrator.read_team_transcript(self.board, self.sid))
        self.assertNotEqual(result['revision'], bare['revision'])
        schedule, gate, deploy = [event['trigger'] for event in result['messages']]
        self.assertEqual((schedule['kind'], schedule['run_id']), ('schedule', run['run_id']))
        self.assertEqual((gate['kind'], gate['user_note']), ('gate_rework', '先查失败用例'))
        self.assertEqual((deploy['kind'], deploy['batch_seq'], deploy['receipt']),
                         ('post_deploy_continue', 7, ['健康检查通过']))
        self.assertTrue(all(entry['entry_kind'] == 'user' for entry in teams.list_ledger_entries(self.sid)))

    def test_host_request_projection_updates_revision_and_delta_without_matching_the_human_outbox(self):
        prompts = [
            ('user', '人工任务'),
            ('assistant', '第一次回复'),
            ('user', '<session-board-request>dispatch-first</session-board-request>\n系统任务一'),
            ('assistant', '第二次回复'),
            ('user', '<session-board-request>dispatch-second</session-board-request>\n系统任务二'),
            ('assistant', '第三次回复'),
        ]
        path = self.data / 'rollout.jsonl'
        path.write_text(''.join(json.dumps({
            'timestamp': f'2026-12-18T10:00:{idx:02d}Z', 'type': 'response_item',
            'payload': {'type': 'message', 'role': role,
                        'content': [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}]},
        }) + '\n' for idx, (role, text) in enumerate(prompts)), encoding='utf-8')
        self.board.rollout_paths[self.sid] = path
        before = transcripts.read_transcript(self.board, self.sid)
        self.assertEqual(len(before['messages']), 6)
        self.assertIsNotNone(transcripts.cached_transcript_snapshot(self.board, self.sid, has_history=False))
        for rid, text in (('dispatch-first', '节点一'), ('dispatch-second', '节点二')):
            triggers.record_turn_trigger(self.sid, rid, triggers.build_workflow_trigger(display_text=text))
        self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, self.sid, has_history=False))
        after = transcripts.read_transcript(self.board, self.sid)
        self.assertNotEqual(before['revision'], after['revision'])
        self.assertEqual(before['messages'][4]['role'], 'user')
        self.assertEqual(after['messages'][4]['kind'], 'system_trigger')
        with patch.object(transcripts, '_read_projected_transcript', side_effect=AssertionError('rebuilt projected timeline')):
            self.assertEqual(transcripts.read_transcript(self.board, self.sid), after)
        triggers.record_turn_trigger(self.sid, 'dispatch-second', triggers.build_workflow_trigger(display_text='更新节点'))
        self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, self.sid, has_history=False))
        refreshed = transcripts.read_transcript(self.board, self.sid)
        self.assertNotEqual(refreshed['revision'], after['revision'])
        self.assertEqual(refreshed['messages'][4]['trigger']['summary'], '更新节点')
        followup_outbox.upsert('human-request', self.sid, 'codex', '系统任务二')
        followup_outbox.upsert('human-matches', self.sid, 'codex', '人工任务')
        self.assertEqual(transcripts.read_transcript(self.board, self.sid), refreshed)
        self.assertFalse(followup_outbox.request_status(self.sid, 'human-request')['landed'])
        self.assertTrue(followup_outbox.request_status(self.sid, 'human-matches')['landed'])
        delta = transcripts.transcript_since(after, 5)
        self.assertEqual(delta['start'], 4)
        self.assertEqual(delta['messages'], after['messages'][4:])
        self.assertIn('ee', delta['prefix_sig'].split(':')[-1].split(','))

    def test_cli_sends_an_exact_request_tag_and_records_the_trigger_before_dispatch(self):
        trigger = triggers.build_workflow_trigger(display_text='继续', prompt='完整任务')
        from tatai.web.handlers import worktree

        def accept(_board, _sid, **kwargs):
            rid = kwargs['request_id']
            self.assertEqual(triggers.load_session_triggers(self.sid, [rid]), {rid: trigger})
            self.assertEqual(kwargs['prompt'], f'<session-board-request>{rid}</session-board-request>\n完整任务')
            self.assertEqual(kwargs['clean_prompt'], '继续')
            self.board.followups[self.sid] = {'client_request_id': rid, 'status': 'running'}

        with (
            patch.object(worktree, 'bound_worktree', return_value=None),
            patch.object(worktree, 'main_readonly_root', return_value=None),
            patch.object(worktree, 'restore_cleaned_worktree_cwd'),
            patch.object(dispatch, 'launch_codex_followup', side_effect=accept),
            patch.object(dispatch, 'launch_claude_followup', side_effect=accept),
            patch.object(dispatch, 'launch_antigravity_followup', side_effect=accept),
        ):
            for provider in ('codex', 'claude', 'antigravity'):
                rid = f'automatic-{provider}'
                dispatch.launch_cli_followup_spec(self.board, self.sid, {
                    'provider': provider, 'request_id': rid, 'prompt': '完整任务',
                    'clean_prompt': '继续', 'system_trigger': trigger,
                })
                self.assertTrue(self.board.followups[self.sid]['suppress_outbox'])
                self.assertEqual(dispatch.cli_dispatch_prompt(
                    self.board, provider, self.sid,
                    f'<session-board-request>{rid}</session-board-request>\n完整任务', rid, force_request_tag=True,
                ).count('<session-board-request>'), 1)

    def test_antigravity_sidecar_records_before_sending(self):
        rid = 'sidecar-workflow'
        trigger = triggers.build_workflow_trigger(display_text='继续')
        from tatai.web.handlers import worktree

        def accept(_board, _sid, spec):
            self.assertEqual(triggers.load_session_triggers(self.sid, [rid]), {rid: trigger})
            self.assertIs(spec['system_trigger'], trigger)
            self.assertIn(f'<session-board-request>{rid}</session-board-request>', spec['prompt'])
            self.board.followups[self.sid] = {'client_request_id': rid, 'status': 'starting'}

        with (
            patch.object(worktree, 'bound_worktree', return_value=None),
            patch.object(worktree, 'main_readonly_root', return_value=None),
            patch.object(worktree, 'restore_cleaned_worktree_cwd'),
            patch.object(dispatch, 'dispatch_app_followup', side_effect=accept),
        ):
            dispatch.dispatch_antigravity_sidecar_followup(self.board, self.sid, {
                'provider': 'antigravity', 'request_id': rid,
                'prompt': '完整任务', 'system_trigger': trigger,
            })
        self.assertTrue(self.board.followups[self.sid]['suppress_outbox'])
