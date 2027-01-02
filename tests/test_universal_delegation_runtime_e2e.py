"""Isolated end-to-end checks for generic control transfers and evidence chains."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sys
import subprocess
import threading
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.core import teams, team_orchestrator as engine
from tatai.core.orchestration import delegation_runtime as runtime
from tests.test_team_sticky_mention import TeamTurnSandbox


class PureRuntimeTests(unittest.TestCase):
    def test_direct_handoff_bounded_and_traceable(self):
        result = dict(clean_reply='upstream raw evidence', changed_files=['src/a.py'], verdict='PASS', reply_meta={'step_status': 'ok'})
        records = {'n1': ({'id': 'builder', 'mention': 'builder', 'name': 'Builder'}, '', {}, 'build', result),
                   'other': ({}, '', {}, 'other', {'clean_reply': 'must not leak'})}
        text = runtime.build_dag_upstream_handoff_block(['n1'], records, set(), {})
        for value in ('src/a.py', 'upstream raw evidence', 'n1', 'node_receipt', 'PASS', '@builder'):
            self.assertIn(value, text)
        self.assertNotIn('must not leak', text)
        self.assertLessEqual(len(runtime.build_dag_upstream_handoff_block(['n1'] * 10, records, set(), {}, max_total=50)), 50)
        self.assertIn('异步', runtime.build_dag_upstream_handoff_block(['n1'], records, {'n1'}, {}))

    def test_watch_fail_closed(self):
        waiting = {'clean_reply': '<tower-watch-still-waiting summary="running" />', 'reply_meta': {}}
        self.assertEqual(runtime.evaluate_watch_inspector_result(waiting), ('quiet_noop', 'running'))
        for extra in ('<tower-watch-done />', '<tower-watch-escalate />', '<tower-deploy-after-merge>done</tower-deploy-after-merge>',
                      '<tower-checkpoint/>', '<tower-design-confirm/>', '<tower-merge-to-main/>', '<tower-question/>'):
            self.assertEqual(runtime.evaluate_watch_inspector_result(dict(waiting, clean_reply=waiting['clean_reply'] + extra))[0], 'escalate')
        for changes in ({'changed_files': ['x']}, {'reply_meta': {'worker_error': True}},
                        {'reply_meta': {'step_status': 'blocked'}}, {'control_intents': [{}]}, {'clean_reply': 'unknown'}, {'raw_reply': '<tower-deploy-after-merge>done</tower-deploy-after-merge>'}):
            self.assertEqual(runtime.evaluate_watch_inspector_result(dict(waiting, **changes))[0], 'escalate')
        self.assertEqual(runtime.evaluate_watch_inspector_result(waiting, unexpected_writes=['x'])[0], 'escalate')

    def test_contracts_do_not_guess_prose(self):
        payload = dict(file_boundaries=['src/a.py', 'lib'], verify_commands=['python -m unittest'])
        self.assertEqual(runtime.extract_spec_contract(json.dumps(payload)), payload)
        text = '<tower-spec>\n## 文件边界\n- `src/a.py`\n- lib/core.py\n## 验收命令\n- `python -m unittest`\n## 说明\nfoo/bar.py\n</tower-spec>'
        self.assertEqual(runtime.extract_spec_contract(text)['file_boundaries'], ['src/a.py', 'lib/core.py'])
        self.assertEqual(runtime.extract_spec_contract('调研 src/a.py')['file_boundaries'], [])
        self.assertEqual(runtime.extract_spec_contract('{"file_boundaries":"src"}')['file_boundaries'], ['src'])
        self.assertEqual(runtime.extract_spec_contract('## 文件边界\n- src')['file_boundaries'], ['src'])
        self.assertEqual(runtime.detect_steward_boundary_violation(['src/a.py', 'lib/a.py', 'lib2/a.py', 'tests/x.py', '.ui-audit/a.png'], payload['file_boundaries']), ['lib2/a.py'])
        self.assertEqual(runtime.detect_steward_boundary_violation(['x.py'], []), [])

    def test_post_verify_resolver_closed(self):
        self.assertFalse(runtime._result_failed({'changed_files': ['.ui-audit/shot.png']}, allow_audit_artifacts=True))
        self.assertTrue(runtime._result_failed({'changed_files': ['src/main.py']}, allow_audit_artifacts=True))
        self.assertTrue(runtime._result_failed({'changed_files': ['.ui-audit/shot.png']}))
        roles = [dict(id='builder', mention='dev', name='Developer', enabled=True, permission_mode='write')]
        for key in ('builder', 'dev', 'Developer', None):
            item = dict(id='v', mode='ops', brief='verify')
            if key: item['to'] = key
            nodes, error = runtime.resolve_post_deploy_verify_nodes([item], roles, {})
            self.assertFalse(error)
            self.assertEqual(nodes[0]['role']['id'], 'builder')
        for invalid in ([dict(id='v', mode='code', brief='write')], [dict(id='v', brief='x', depends_on=['v'])], [dict(id='v', brief='x', to='missing')]):
            self.assertTrue(runtime.resolve_post_deploy_verify_nodes(invalid, roles, {})[1])
        self.assertTrue(runtime.resolve_post_deploy_verify_nodes([dict(id='v', brief='x')], [dict(roles[0], manual_only=True)], {})[1])


class RuntimeSandbox(TeamTurnSandbox):
    def setUp(self):
        super().setUp()
        self.board.read_markers = {}
        self.enterContext(patch.object(engine, '_is_codex_cli_available', return_value=True))
        self.enterContext(patch.object(engine.app_server_bridge, 'resolve_aiden_model_availability', side_effect=lambda model, **kw: {'available': True, 'reason': '', 'model': model, 'provider': model.partition('/')[0]}))
        self.enterContext(patch.object(engine.app_server_bridge, 'resolve_aiden_gemini_route', return_value={'available': True}))

    def configs(self):
        catalog = json.loads(teams.DEFAULT_TEAM_CATALOG_PATH.read_text())['presets']
        configs = [deepcopy(c) for c in catalog]
        flat = teams.daily_dev_preset()
        flat['roles'] = [dict(r, level='') for r in flat['roles']]
        configs.append(flat)
        return configs

    def install_config(self, config):
        config = deepcopy(config)
        config['final_gate'] = {'enabled': False}
        for r in config['roles']:
            r['pause_after'] = False
        self.sid = str(uuid.uuid4())
        self.board.sessions[self.sid] = {'cwd': str(self.workspace), 'provider': 'antigravity'}
        teams.enable_team_session(self.sid, config, virtual_root=True)
        self.cfg = teams.get_team_session(self.sid)['config']
        return config

    def run_inline(self, worker, **options):
        thread_api = Mock(wraps=threading)
        thread_api.Thread.side_effect = lambda *, target, **kwargs: Mock(start=target)
        with patch.object(engine, 'threading', thread_api), patch.object(engine, '_notify_completed_turn_archive') as completed_archive, \
                patch.object(engine, '_should_call_archive_bridge', return_value=False):
            engine.start_team_turn(self.board, self.sid, worker_executor=worker, **options)
        self.assertNotEqual(self.state()['last_turn_outcome'], 'failed', self.state().get('last_error'))
        return completed_archive


class RuntimeE2ETests(RuntimeSandbox, unittest.TestCase):
    def test_periodic_inspector_intercepts_all_catalogs_and_flat(self):
        for cfg in self.configs():
            self.install_config(cfg)
            controller = teams.coordinator_role_id(cfg)
            inspector = teams.resolve_watch_inspector_role(cfg, controller)
            worker = Mock(return_value=('<tower-watch-still-waiting summary="后台运行中" />', None))
            self.run_inline(worker, prompt='只读查看后台状态', record_user_entry=False, request_id='watch-' + cfg['id'],
                system_trigger={'kind': 'async_watch', 'watch_trigger': 'periodic_check', 'team_controller_role_id': controller})
            self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], [inspector['id']])
            self.assertTrue(any(e['meta'].get('kind') == 'watch_inspector_intercepted' for e in teams.list_ledger_entries(self.sid)))

    def test_periodic_done_error_writes_and_stage_expiry_wake_controller(self):
        for variant in ('done', 'error', 'writes', 'stage_expired'):
            self.install_config(self.configs()[0])
            controller = teams.coordinator_role_id(self.cfg)
            inspector = teams.resolve_watch_inspector_role(self.cfg, controller)
            def execute(role, prompt, *args, **kwargs):
                if role['id'] == inspector['id']:
                    if variant == 'error': raise RuntimeError('query unavailable')
                    if variant == 'writes': (self.workspace / 'bad.py').write_text('x=1')
                    return ('<tower-watch-done/>', None) if variant == 'done' else ('<tower-watch-still-waiting summary="running"/>', None)
                return ('原主控已处理异常并完成。', None)
            worker = Mock(side_effect=execute)
            self.run_inline(worker, prompt='只读查看后台状态', record_user_entry=False, request_id='watch-' + variant,
                system_trigger={'kind': 'async_watch', 'watch_trigger': 'periodic_check', 'team_controller_role_id': controller,
                                'raw_context': {'stage_expired': variant == 'stage_expired'}})
            called = [c.args[0]['id'] for c in worker.call_args_list]
            self.assertIn(controller, called)
            if variant == 'stage_expired': self.assertNotIn(inspector['id'], called)
            if (self.workspace / 'bad.py').exists(): (self.workspace / 'bad.py').unlink()

    def test_single_role_watch_falls_back(self):
        cfg = self.cfg
        controller = teams.coordinator_role_id(cfg)
        cfg = dict(cfg, entry_role=controller, roles=[r for r in cfg['roles'] if r['id'] == controller])
        self.install_config(cfg)
        worker = Mock(return_value=('已完成。<tower-watch-done/>', None))
        self.run_inline(worker, prompt='看进度', record_user_entry=False,
                        system_trigger={'kind': 'async_watch', 'watch_trigger': 'periodic_check'})
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], [controller])

    def test_post_deploy_auto_chain_cross_catalogs(self):
        for cfg in self.configs():
            self.install_config(cfg)
            owner = teams.coordinator_role_id(cfg)
            verifier = teams.resolve_watch_inspector_role(cfg, owner)
            reporter = teams.resolve_execution_steward_role(cfg, owner)
            worker = Mock(return_value=('验收已通过，截图 .ui-audit/passed.png。', None))
            self.run_inline(worker, prompt='部署健康已通过', record_user_entry=False, request_id='post-' + cfg['id'],
                user_meta=dict(internal_worktree_task='post_deploy_continue', batch_state='settled', handoff_role_id=owner,
                    post_verify_auto_close=True, post_verify=[dict(id='api', to=verifier['id'], mode='ops', brief='接口验收'),
                    dict(id='ui', to=verifier['id'], mode='ops', brief='界面验收', depends_on=['api'])]))
            self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], [verifier['id'], verifier['id'], reporter['id']])
            self.assertIn('node_receipt', worker.call_args_list[1].args[1])
            self.assertEqual(worker.call_args_list[1].args[2], '界面验收')
            replies = [e for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'role_reply']
            self.assertTrue(replies[-1]['meta']['is_coordinator'])
            self.assertFalse(replies[-1]['meta']['is_intermediate'])
            self.assertTrue(any(e['meta'].get('kind') == 'post_deploy_verify_chain' and e['meta']['all_green'] for e in teams.list_ledger_entries(self.sid)))

    def test_post_chain_failures_skip_or_cancel_and_wake_owner(self):
        for variant in ('blocked_deploy', 'continue', 'revise', 'write', 'bad_target'):
            self.install_config(self.configs()[0])
            owner = teams.coordinator_role_id(self.cfg)
            verifier = teams.resolve_watch_inspector_role(self.cfg, owner)
            def execute(role, prompt, *args, **kwargs):
                if role['id'] == verifier['id']:
                    if variant == 'write': (self.workspace / 'bad.py').write_text('x=1')
                    return ('验收失败 <tower-verdict status="REVISE">失败</tower-verdict>', None) if variant == 'revise' else ('接口验收通过。', None)
                return ('原发起主控已处理回执。', None)
            worker = Mock(side_effect=execute)
            self.run_inline(worker, prompt='部署回执', record_user_entry=False, request_id='post-' + variant,
                user_meta=dict(internal_worktree_task='post_deploy_continue', batch_state='blocked' if variant == 'blocked_deploy' else 'settled',
                    handoff_role_id=owner, post_verify_auto_close=False if variant == 'continue' else True, continue_after_deploy=variant == 'continue',
                    post_verify=[dict(id='a', to='missing' if variant == 'bad_target' else verifier['id'], mode='review' if variant == 'revise' else 'ops', brief='接口验收'),
                    dict(id='b', to=verifier['id'], mode='ops', brief='界面验收', depends_on=['a'])]))
            called = [c.args[0]['id'] for c in worker.call_args_list]
            self.assertEqual(called.count(owner), 1, (variant, called, [(e['text'], e['meta']) for e in teams.list_ledger_entries(self.sid)]))
            if variant in ('blocked_deploy', 'bad_target'): self.assertNotIn(verifier['id'], called)
            elif variant != 'continue': self.assertEqual(called.count(verifier['id']), 1)
            if (self.workspace / 'bad.py').exists(): (self.workspace / 'bad.py').unlink()

    def test_downward_handoff_and_release_cross_catalogs(self):
        for cfg in self.configs():
            self.install_config(cfg)
            senior = teams.coordinator_role_id(cfg)
            steward = teams.resolve_execution_steward_role(cfg, senior)
            teams.update_team_state(self.sid, sticky_role_id=senior, sticky_role_source='user_mention')
            spec = '<tower-spec>\n## 文件边界\n- src/allowed.py\n## 验收命令\n- python -m unittest\n</tower-spec>'
            def execute(role, prompt, *args, **kwargs):
                if role['id'] == senior:
                    return (spec + '\n<tower-delegate to="auto" handoff="steward">在边界内推进与收口</tower-delegate>', None)
                state = self.state()
                self.assertTrue(state['execution_steward']['active'])
                self.assertEqual(state['sticky_role_id'], senior)
                self.assertEqual(state['sticky_role_source'], 'user_mention')
                self.assertIn('锁定契约', prompt)
                return ('已按契约完成并全绿。', None)
            worker = Mock(side_effect=execute)
            self.run_inline(worker, prompt='按已定方案开工', user_meta={}, request_id='handoff-' + cfg['id'],
                system_trigger={'kind': 'gate_rework'}, record_user_entry=False)
            called = [c.args[0]['id'] for c in worker.call_args_list]
            self.assertIn(steward['id'], called)
            state = self.state()
            self.assertIsNone(state.get('execution_steward'))
            self.assertEqual(state['sticky_role_id'], senior)
            self.assertEqual(state['sticky_role_source'], 'user_mention')

    def test_lifecycle_preserves_async_and_deploy_but_releases_completed(self):
        state = dict(sticky_role_id='builder', sticky_role_source='steward_handoff', execution_steward={'active': True})
        self.assertEqual(engine._release_completed_sticky_role(self.cfg, state, outcome='awaiting_async'), {})
        self.assertEqual(engine._release_completed_sticky_role(self.cfg, state, outcome='completed', waiting_for_deploy=True), {})
        self.assertIsNone(engine._release_completed_sticky_role(self.cfg, state, outcome='completed')['execution_steward'])

    def test_human_reply_preserves_pending_steward_until_deploy_continuation(self):
        for pending in ('deploy', 'watch'):
            with self.subTest(pending=pending):
                self.install_config(self.flat_runtime_config())
                contract = dict(text='原锁定契约', spec_seq=1, role_id='lead')
                grant = dict(active=True, role_id='builder', granted_by='lead', granted_at=1,
                             handoff_id='pending-delivery', spec_text=contract['text'])
                teams.update_team_state(self.sid, execution_steward=grant, active_locked_spec=contract,
                                        sticky_role_id='builder', sticky_role_source='steward_handoff')
                worker = Mock(return_value=('已答复。<tower-no-proposal/>', None))
                with patch.object(engine.runtime_bridge, 'clear_blackboard_contract') as clear, \
                        patch.object(engine, '_run_dynamic_flow', wraps=engine._run_dynamic_flow) as flow, \
                        patch('tatai.web.handlers.worktree.worktree_delivery_busy',
                              return_value='deploy_active' if pending == 'deploy' else ''), \
                        patch.object(engine.schedule_store, 'session_has_active_watch', return_value=pending == 'watch'):
                    self.run_inline(worker, prompt='现在做到哪一步了？', record_user_entry=True)
                self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], [teams.entry_role_id(self.cfg)])
                self.assertFalse(worker.call_args.args[0].get('_execution_steward_active', False))
                self.assertFalse(flow.call_args.kwargs['direct_mention'])
                self.assertEqual(self.state()['execution_steward'], grant)
                self.assertEqual(self.state()['active_locked_spec'], contract)
                self.assertIsNone(self.state().get('sticky_role_source'))
                clear.assert_not_called()

                worker.reset_mock()
                self.run_inline(worker, prompt='部署验收', record_user_entry=False,
                                user_meta=dict(internal_worktree_task='post_deploy_continue', batch_state='settled'))
                self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], ['builder'])
                self.assertIsNone(self.state().get('execution_steward'))
                self.assertIsNone(self.state().get('active_locked_spec'))

    def test_independent_schedule_uses_user_entry_with_active_steward(self):
        for kind in ('schedule', 'schedule_new'):
            with self.subTest(kind=kind):
                self.install_config(self.flat_runtime_config())
                teams.update_team_state(self.sid,
                    execution_steward=dict(active=True, role_id='builder', granted_by='lead', granted_at=1),
                    sticky_role_id='builder', sticky_role_source='steward_handoff')
                worker = Mock(return_value=('定时任务已完成。<tower-no-proposal/>', None))
                self.run_inline(worker, prompt='运行独立定时检查', record_user_entry=False, system_trigger={'kind': kind})
                self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], [teams.entry_role_id(self.cfg)])

    def test_runtime_dag_precise_dependency_and_failure_cancel(self):
        for fail in (False, True):
            cfg = self.flat_runtime_config()
            self.install_config(cfg)
            issued = False
            def execute(role, prompt, *args, **kwargs):
                nonlocal issued
                if role['id'] == 'lead':
                    if issued: return ('原始回执已核对，完成收口。<tower-no-proposal/>', None)
                    issued = True
                    return ('<tower-delegate to="builder" id="build" mode="code" scope="src/a.py">实现并定向验证</tower-delegate>\n'
                            '<tower-delegate to="sensor" id="check" mode="ops" depends_on="build">检查上游产物</tower-delegate>', None)
                if role['id'] == 'builder':
                    if fail: raise RuntimeError('build failed original cause')
                    (self.workspace / 'src').mkdir(exist_ok=True)
                    (self.workspace / 'src/a.py').write_text('value = 1')
                    return ('upstream raw evidence 定向验证通过。', None)
                self.assertEqual(args[0], '检查上游产物')
                self.assertNotIn('【直接上游精准交接】', args[0])
                for anchor in ('src/a.py', 'upstream raw evidence', 'node_receipt', 'node_id='):
                    self.assertIn(anchor, prompt)
                return ('下游定向核验通过。', None)
            worker = Mock(side_effect=execute)
            self.run_inline(worker, prompt='实现并验证', request_id='dag-' + str(fail))
            calls = [c.args[0]['id'] for c in worker.call_args_list]
            self.assertEqual(calls.count('sensor'), 0 if fail else 1)
            stats = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'dag_execution_summary'][-1]
            self.assertEqual(stats['node_count'], 2)
            self.assertEqual(stats['dep_edge_count'], 1)
            self.assertEqual(stats['targeted_handoff_count'], 0 if fail else 1)
            self.assertEqual(stats['canceled_count'], 1 if fail else 0)

    def flat_runtime_config(self):
        def role(key, can_delegate=False):
            return dict(id=key, mention=key, name=key, host='codex', harness='cli', model='gpt-6.2-sol',
                        effort='medium', enabled=True, prompt='', permission_mode='write', can_delegate=can_delegate)
        return dict(id='flat-runtime', name='Flat runtime', mode='dynamic', coordinator_role='lead', entry_role='lead',
                    roles=[role('lead', True), role('builder'), role('sensor')], final_gate={'enabled': False}, auto_chain=False)

    def test_steward_failure_and_boundary_revoke_to_grantor(self):
        for variant in ('explicit', 'boundary', 'rework', 'deploy', 'legacy_deploy', 'conflict'):
            cfg = self.flat_runtime_config()
            self.install_config(cfg)
            teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead',
                handoff_id='local-grant', spec_text='locked', file_boundaries=['src/allowed.py'], verify_commands=[],
                rework_failures=2 if variant == 'rework' else 0), sticky_role_id='builder', sticky_role_source='user_mention')
            def execute(role, prompt, *args, **kwargs):
                if role['id'] == 'builder':
                    if variant == 'explicit': return ('<tower-delegate to="lead" escalate="true">需改契约</tower-delegate>', None)
                    (self.workspace / 'outside.py').write_text('value = 1')
                    return ('当前工作已完成。', None)
                self.assertIsNone(self.state().get('execution_steward'))
                return ('原主控接回并处理完成。<tower-no-proposal/>', None)
            worker = Mock(side_effect=execute)
            options = dict(prompt='继续推进', record_user_entry=False, request_id='revoke-' + variant)
            if variant in ('deploy', 'legacy_deploy'):
                options['user_meta'] = dict(internal_worktree_task='post_deploy_continue', batch_state='blocked', handoff_role_id='builder',
                    post_verify=[dict(id='verify', to='sensor', mode='ops', brief='验收')] if variant == 'deploy' else [], post_verify_auto_close=True)
            if variant == 'conflict':
                options['user_meta'] = {'internal_worktree_task': 'resolve_conflict'}
            self.run_inline(worker, **options)
            self.assertEqual([c.args[0]['id'] for c in worker.call_args_list][-1], 'lead', variant)
            state = self.state()
            self.assertIsNone(state.get('execution_steward'))
            self.assertEqual(state['sticky_role_id'], 'builder')
            self.assertEqual(state['sticky_role_source'], 'user_mention')
            (self.workspace / 'outside.py').unlink(missing_ok=True)

    def test_missing_spec_handoff_closed_and_single_role_no_steward(self):
        cfg = self.flat_runtime_config()
        self.install_config(cfg)
        first = True
        def execute(role, prompt, *args, **kwargs):
            nonlocal first
            if first:
                first = False
                return ('<tower-delegate to="auto" handoff="steward">推进</tower-delegate>', None)
            return ('缺少锁定契约，未交棒。<tower-no-proposal/>', None)
        worker = Mock(side_effect=execute)
        self.run_inline(worker, prompt='执行工作', request_id='no-spec')
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], ['lead', 'lead'])
        self.assertTrue(any(e['meta'].get('kind') == 'steward_handoff_rejected' for e in teams.list_ledger_entries(self.sid)))
        self.assertIsNone(teams.resolve_execution_steward_role(dict(cfg, roles=cfg['roles'][:1]), 'lead'))

    def test_post_verify_restart_reads_receipts_without_rerunning_nodes(self):
        self.install_config(self.flat_runtime_config())
        payload = dict(batch_state='settled', handoff_role_id='lead', post_verify_auto_close=True,
                       post_verify=[dict(id='a', to='sensor', mode='ops', brief='核验')])
        worker = Mock(return_value=('已核验通过。', None))
        for _ in range(2):
            handled, _, _ = engine._run_post_deploy_verify_chain(self.board, self.sid, self.cfg,
                teams.active_roles(self.cfg), '部署回执', payload, request_id='stable-post', turn_start_seq=0,
                stop_event=threading.Event(), worker_executor=worker)
            self.assertTrue(handled)
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list].count('sensor'), 1)

    def test_two_failed_worker_waves_revoke_steward(self):
        self.install_config(self.flat_runtime_config())
        teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead',
            handoff_id='bounded-rework', file_boundaries=['src/allowed.py'], spec_text='locked', rework_failures=0),
            sticky_role_id='builder', sticky_role_source='steward_handoff')
        rounds = []
        def execute(role, prompt, *args, **kwargs):
            if role['id'] == 'builder':
                rounds.append(self.state()['execution_steward']['rework_failures'])
                return ('<tower-delegate to="sensor" id="fix" mode="code" scope="src/allowed.py">局部返修并定向测试</tower-delegate>\n'
                        '<tower-delegate to="sensor" id="check" mode="ops" depends_on="fix">验收返修结果</tower-delegate>', None)
            if role['id'] == 'sensor': raise RuntimeError('targeted test failed original cause')
            self.assertIsNone(self.state().get('execution_steward'))
            return ('原高级主控已接回处理。<tower-no-proposal/>', None)
        worker = Mock(side_effect=execute)
        self.run_inline(worker, prompt='按契约继续', record_user_entry=False, request_id='two-waves')
        self.assertEqual(rounds, [0, 1])
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list][-1], 'lead')

    def test_post_deploy_verification_and_closeout_failures_preserve_user_mention(self):
        for failing_role in ('sensor', 'builder'):
            with self.subTest(failing_role=failing_role):
                self.install_config(self.flat_runtime_config())
                teams.update_team_state(self.sid,
                    execution_steward=dict(active=True, role_id='builder', granted_by='lead', granted_at=1),
                    sticky_role_id='builder', sticky_role_source='user_mention')

                def execute(role, prompt, *args, **kwargs):
                    if role['id'] == failing_role:
                        raise RuntimeError('original post-deploy failure')
                    return ('验收回执已核对。<tower-no-proposal/>', None)

                worker = Mock(side_effect=execute)
                self.run_inline(worker, prompt='部署回执', record_user_entry=False, request_id='post-deploy-failure',
                    user_meta=dict(internal_worktree_task='post_deploy_continue', batch_state='settled',
                        handoff_role_id='builder', post_verify_auto_close=True,
                        post_verify=[dict(id='v', to='sensor', mode='ops', brief='核验')]))
                expected = ['sensor', 'builder', 'lead'] if failing_role == 'builder' else ['sensor', 'lead']
                self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], expected)
                stats = [e['meta'] for e in teams.list_ledger_entries(self.sid)
                         if e['meta'].get('kind') == 'post_deploy_verify_chain'][-1]
                self.assertEqual(stats['all_green'], failing_role == 'builder')
                self.assertFalse(stats['auto_closed'])
                self.assertEqual(stats['escalated_reason'],
                                 'closeout_failed' if failing_role == 'builder' else 'verification_failed_or_canceled')
                state = self.state()
                self.assertEqual(state['sticky_role_id'], 'builder')
                self.assertEqual(state['sticky_role_source'], 'user_mention')
                self.assertIsNone(state.get('execution_steward'))

    def test_upstream_context_is_dynamic_in_compact_and_legacy_prompts(self):
        for setting in (True, False):
            self.assertIs(teams.validate_team_config(dict(self.flat_runtime_config(), sync_auto_review=setting))['sync_auto_review'], setting)
        self.install_config(self.flat_runtime_config())
        role = teams.active_roles(self.cfg)[1]
        task = '纯净下游任务'
        handoff = '【直接上游精准交接】\nnode_id=upstream-node；原始回执 upstream proof'
        states = [dict(enabled=True, mcp_control_active=True, is_cold_session=True,
                       blackboard_text='', blackboard_version=0,
                       rules_version=teams.COMPACT_PROMPT_RULES_VERSION,
                       visual_rules_version=teams.COMPACT_VISUAL_RULES_VERSION) for _ in range(2)]
        for cold in (True, False):
            with patch.object(teams, 'list_ledger_entries', return_value=[]), \
                    patch.object(teams, 'supports_interactive_archive_binding', return_value=False):
                base, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, task,
                    lifecycle_state=states[0], action_mode='code')
                prompt, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, task,
                    lifecycle_state=states[1], action_mode='code',
                    upstream_handoff_context=' \n<tower-team-context>\n' + handoff + '\n</tower-team-context> ')
            self.assertEqual(teams.strip_team_envelopes(prompt), task)
            self.assertEqual(prompt.count('<tower-team-context>'), 1)
            self.assertIn(handoff, prompt.split('</tower-team-context>')[0])
            self.assertEqual(states[0]['outer_rules_chars'], states[1]['outer_rules_chars'])
            self.assertLessEqual(states[1]['outer_rules_chars'], 750)
            self.assertNotIn(handoff, states[1]['static_rules'])
            if not cold:
                self.assertEqual(states[1]['static_rules'], '')
                self.assertEqual(states[1]['outer_rules_chars'], 0)
            for state in states:
                state['is_cold_session'] = False
        legacy, _ = teams.build_worker_prompt_with_delta(self.sid, self.cfg, role, task,
            upstream_handoff_context=handoff)
        self.assertIn(handoff, legacy.split('</tower-team-context>')[0])
        self.assertEqual(teams.strip_team_envelopes(legacy), task)

    def test_quiet_inspection_keeps_steward_and_skips_completed_archive(self):
        self.install_config(self.flat_runtime_config())
        grant = dict(active=True, role_id='builder', granted_by='lead', handoff_id='saved-grant',
                     spec_text='locked', file_boundaries=['src'], rework_failures=0)
        teams.update_team_state(self.sid, execution_steward=grant, sticky_role_id='builder',
                                sticky_role_source='steward_handoff')
        worker = Mock(return_value=('<tower-watch-still-waiting summary="后台仍运行"/>', None))
        archive = self.run_inline(worker, prompt='查看后台状态', request_id='quiet-saved-steward', record_user_entry=False,
            system_trigger={'kind': 'async_watch', 'watch_trigger': 'periodic_check', 'team_controller_role_id': 'builder'})
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], ['sensor'])
        self.assertEqual(self.state()['last_turn_outcome'], 'awaiting_async')
        self.assertEqual(self.state()['sticky_role_id'], 'builder')
        self.assertEqual(self.state()['sticky_role_source'], 'steward_handoff')
        self.assertEqual(self.state()['execution_steward'], grant)
        archive.assert_not_called()

    def test_pipeline_does_not_enter_post_verify_dynamic_flow(self):
        cfg = dict(self.flat_runtime_config(), mode='pipeline')
        self.install_config(cfg)
        worker = Mock(return_value=('流水线步骤完成。', None))
        with patch.object(engine, '_run_post_deploy_verify_chain') as verify, patch.object(engine, '_run_dynamic_flow') as dynamic:
            self.run_inline(worker, prompt='部署回执', record_user_entry=False, request_id='pipeline-post',
                user_meta=dict(internal_worktree_task='post_deploy_continue', batch_state='settled',
                    post_verify=[dict(id='v', to='sensor', mode='ops', brief='核验')], post_verify_auto_close=True))
        verify.assert_not_called()
        dynamic.assert_not_called()


class MilestoneEngineE2ETests(RuntimeSandbox, unittest.TestCase):
    """Engine paths use real isolated storage with deterministic worker receipts."""
    def flat_runtime_config(self):
        cfg = RuntimeE2ETests.flat_runtime_config(self)
        cfg['entry_role_pinned'] = True
        return cfg

    def test_independent_entry_explicit_and_objective_escalation(self):
        for variant in ('four', 'five', 'risk', 'explicit', 'twice', 'reset'):
            with self.subTest(variant=variant):
                cfg = dict(self.flat_runtime_config(), entry_role='builder')
                self.install_config(cfg)
                attempts = 0
                def worker(role, prompt, instr):
                    nonlocal attempts
                    if role['id'] == 'lead':
                        return ('接管完成。<tower-no-proposal/>', None)
                    attempts += 1
                    if variant == 'explicit':
                        return ('<tower-delegate to="lead" escalate="true">请接管</tower-delegate>', None)
                    if variant in ('twice', 'reset'):
                        return ('测试失败 FAILED (failures=1)' if variant == 'twice' or attempts == 1 else 'Ran 3 tests in 0.01s OK', None)
                    paths = ['src/mod%d.py' % i for i in range(4 if variant == 'four' else 5)]
                    if variant == 'risk': paths = ['src/auth.py']
                    for path in paths:
                        target = self.workspace / path
                        target.parent.mkdir(exist_ok=True)
                        target.write_text('value = 1')
                    return ('Ran 3 tests in 0.01s OK', None)
                calls = Mock(side_effect=worker)
                # Force one same-turn retry of a true failed verification, not a model gate count.
                def audit(*args, **kwargs):
                    return dict(gate_verdict='REJECT', summary='定向验证失败', hard_issues=[], item_updates=[]) if attempts == 1 and variant in ('twice', 'reset') else None
                with patch.object(engine, '_audit_closing_reply', side_effect=audit), \
                        patch.object(engine, '_closing_deterministic_issue', return_value=True), \
                        patch.object(engine, '_gate_rework_instruction', return_value='复跑定向测试'):
                    self.run_inline(calls, prompt='完成局部修改')
                ids = [c.args[0]['id'] for c in calls.call_args_list]
                self.assertEqual('lead' in ids, variant in ('five', 'risk', 'explicit', 'twice'), (variant, ids))
                for path in self.workspace.rglob('*.py'): path.unlink()

    def test_chunk_dag_repair_success_exhaustion_and_disabled(self):
        for variant in ('green', 'exhausted', 'disabled', 'timeout', 'contract', 'waiting', 'quota'):
            with self.subTest(variant=variant):
                self.install_config(dict(self.flat_runtime_config(), chunk_self_repair_enabled=variant != 'disabled'))
                issued = False
                attempts = 0
                def worker(role, prompt, instr):
                    nonlocal issued, attempts
                    if role['id'] == 'lead':
                        if issued: return ('已核对回执。<tower-no-proposal/>', None)
                        issued = True
                        return ('<tower-delegate to="builder" id="build" mode="code" scope="src/a.py">实现并测试</tower-delegate>\n'
                                '<tower-delegate to="sensor" id="check" mode="ops" depends_on="build">检查产物</tower-delegate>', None)
                    if role['id'] == 'builder':
                        attempts += 1
                        if attempts > 1:
                            self.assertIn('块内有界自修', prompt)
                            self.assertIn('FAILED', prompt)
                        if variant == 'green' and attempts > 1:
                            return ('Ran 3 tests in 0.01s OK', None)
                        return ('测试失败 FAILED (failures=1)' + ('<tower-step-status>waiting</tower-step-status>' if variant == 'waiting' else ' quota exhausted' if variant == 'quota' else '') + (' TimeoutError' if variant == 'timeout' else ' 契约矛盾' if variant == 'contract' else ''), None)
                    return ('检查通过', None)
                calls = Mock(side_effect=worker)
                self.run_inline(calls, prompt='完成功能块', request_id='repair-' + variant)
                ids = [c.args[0]['id'] for c in calls.call_args_list]
                self.assertEqual(attempts, 2 if variant == 'green' else 3 if variant == 'exhausted' else 1)
                self.assertEqual(ids.count('sensor'), 1 if variant == 'green' else 0)
                events = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'chunk_self_repair_attempt']
                self.assertEqual([e['repair_round'] for e in events], [1] if variant == 'green' else [1, 2] if variant == 'exhausted' else [])
                if variant == 'green': self.assertEqual(ids.count('lead'), 2)

    def test_chunk_normal_wave_repairs_before_settlement(self):
        for parallel in (False, True):
            self.install_config(self.flat_runtime_config())
            issued = False
            attempts = {}
            def worker(role, prompt, instr):
                nonlocal issued
                if role['id'] == 'lead':
                    if issued: return ('完成收口。<tower-no-proposal/>', None)
                    issued = True
                    return ('<tower-delegate to="builder" mode="code" scope="src/a.py">块一测试</tower-delegate>' +
                            ('\n<tower-delegate to="sensor" mode="code" scope="src/b.py">块二测试</tower-delegate>' if parallel else ''), None)
                attempts[role['id']] = attempts.get(role['id'], 0) + 1
                return ('测试失败 FAILED (failures=1)' if attempts[role['id']] == 1 else 'Ran 3 tests in 0.01s OK', None)
            calls = Mock(side_effect=worker)
            self.run_inline(calls, prompt='开发局部功能')
            self.assertEqual(attempts, {'builder': 2, **({'sensor': 2} if parallel else {})})
            self.assertEqual([c.args[0]['id'] for c in calls.call_args_list].count('lead'), 2)

    def test_auto_steward_handoff_integrates_and_failure_revokes(self):
        for variant in ('green', 'repair_green', 'dag_green', 'integration_failure', 'delegated_integration_failure', 'missing_verification', 'wrong_verification', 'disabled', 'blocking'):
            with self.subTest(variant=variant):
                self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=variant != 'disabled'))
                issued = False
                attempts = {}
                spec = '<tower-spec>\n## 文件边界\n- src/a.py\n- src/b.py\n## 验收命令\n- python -m unittest\n</tower-spec>'
                def worker(role, prompt, instr):
                    nonlocal issued
                    if role['id'] == 'lead':
                        if issued: return ('主控核验完成。<tower-no-proposal/>', None)
                        issued = True
                        orders = (spec + '\n<tower-delegate to="builder" id="a" mode="code" scope="src/a.py">块一</tower-delegate>\n'
                                  '<tower-delegate to="sensor" id="b" mode="code" scope="src/b.py">块二</tower-delegate>')
                        if variant == 'dag_green': orders += '\n<tower-delegate to="sensor" id="c" mode="ops" depends_on="a,b">合龙检查</tower-delegate>'
                        return (orders, None)
                    if role.get('_execution_steward_active'):
                        self.assertIn('端到端集成验收', prompt)
                        state = self.state()
                        self.assertTrue(state['execution_steward']['integration_required'])
                        self.assertIsNone(state.get('sticky_role_id'))
                        self.assertIsNone(state.get('sticky_role_source'))
                        if variant == 'delegated_integration_failure':
                            return ('<tower-delegate to="sensor" mode="code" scope="src/b.py">集成验证</tower-delegate>', None)
                        return ('集成测试失败 FAILED (failures=1)' if variant == 'integration_failure' else
                                '已经完成收口' if variant == 'missing_verification' else
                                'unrelated test: Ran 1 test in 0.01s OK' if variant == 'wrong_verification' else 'python -m unittest: Ran 9 tests in 0.01s OK', None)
                    if variant == 'repair_green' and role.get('action_mode') == 'code':
                        attempts[role['id']] = attempts.get(role['id'], 0) + 1
                        if attempts[role['id']] == 1: return ('测试失败 FAILED (failures=1)', None)
                    if variant == 'delegated_integration_failure' and instr == '集成验证':
                        return ('集成测试失败 FAILED (failures=1)', None)
                    if variant == 'blocking': self.install_blocking_alert()
                    return ('Ran 3 tests in 0.01s OK', None)
                calls = Mock(side_effect=worker)
                self.run_inline(calls, prompt='按契约实现')
                events = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['meta'].get('auto_steward_handoff')]
                self.assertEqual(len(events), 0 if variant in ('disabled', 'blocking') else 1)
                self.assertEqual([c.args[0]['id'] for c in calls.call_args_list].count('lead'), 1 if variant in ('green', 'repair_green', 'dag_green') else 2)
                self.assertIsNone(self.state().get('execution_steward'))
                if variant in ('integration_failure', 'delegated_integration_failure', 'missing_verification', 'wrong_verification'):
                    self.assertTrue(any(e['meta'].get('kind') == 'steward_re_escalation' for e in teams.list_ledger_entries(self.sid)))

    def install_blocking_alert(self):
        meta = dict(kind='async_review_alert', alert_id='p1-proof', severity='P1', status='open',
                    summary='越界缺陷证据', findings=[dict(severity='P1', file='src/a.py', reason='确凿缺陷')])
        teams.append_ledger_entry(self.sid, 'system', '越界缺陷证据', meta=meta)
        teams.update_team_state(self.sid, async_review_state=dict(meta, status='alert', blocking_alert=True,
            blocking_review_id='p1-proof', blocking_summary='越界缺陷证据', blocking_turn_seq=1))

    def test_blocking_async_review_revokes_steward_before_and_after_step(self):
        for variant in ('before', 'during', 'dismissed'):
            self.install_config(self.flat_runtime_config())
            teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead',
                handoff_id='grant', spec_text='locked', file_boundaries=['src'], rework_failures=0),
                sticky_role_id='builder', sticky_role_source='steward_handoff')
            if variant != 'during': self.install_blocking_alert()
            if variant == 'dismissed': teams.resolve_async_review_alert(self.sid, 'p1-proof', status='dismissed')
            def worker(role, prompt, instr):
                if role['id'] == 'builder' and variant == 'during': self.install_blocking_alert()
                if role['id'] == 'lead': self.assertIn('确凿缺陷', prompt)
                return ('Ran 3 tests in 0.01s OK <tower-no-proposal/>', None)
            calls = Mock(side_effect=worker)
            self.run_inline(calls, prompt='继续推进', record_user_entry=False)
            self.assertEqual([c.args[0]['id'] for c in calls.call_args_list],
                ['lead'] if variant == 'before' else ['builder', 'lead'] if variant == 'during' else ['builder'])

    def test_repair_boundary_violation_stops_and_wakes_senior(self):
        cfg = dict(self.flat_runtime_config(), entry_role='builder')
        self.install_config(cfg)
        def worker(role, prompt, instr):
            if role['id'] == 'lead': return ('接管越界。<tower-no-proposal/>', None)
            if role['id'] == 'builder':
                return ('<tower-delegate to="sensor" mode="code" scope="src/allowed.py">测试本块</tower-delegate>', None)
            (self.workspace / 'src').mkdir(exist_ok=True)
            (self.workspace / 'src/allowed.py').write_text('allowed = True')
            (self.workspace / 'outside.py').write_text('outside = True')
            return ('测试失败 FAILED (failures=1)', None)
        calls = Mock(side_effect=worker)
        self.run_inline(calls, prompt='执行功能块')
        self.assertEqual([c.args[0]['id'] for c in calls.call_args_list], ['builder', 'sensor', 'lead'])
        self.assertFalse(any(e['meta'].get('kind') == 'chunk_self_repair_attempt' for e in teams.list_ledger_entries(self.sid)))

    def test_restart_retains_reserved_second_repair_and_cancels_downstream(self):
        self.install_config(self.flat_runtime_config())
        attempts = 0
        issued = False
        def worker(role, prompt, instr):
            nonlocal attempts, issued
            if role['id'] == 'lead':
                if issued: return ('回执处理完成。<tower-no-proposal/>', None)
                issued = True
                return ('<tower-delegate to="builder" id="build" mode="code" scope="src/a.py">本块测试</tower-delegate>\n'
                        '<tower-delegate to="sensor" id="next" mode="ops" depends_on="build">检查产物</tower-delegate>', None)
            attempts += 1
            return ('测试失败 FAILED (failures=1)', None)
        calls = Mock(side_effect=worker)
        original = engine._execute_role_step
        def interrupt(*args, **kwargs):
            if args[3]['id'] == 'builder' and '第 2/2 轮' in args[4]:
                raise InterruptedError('simulated service restart')
            return original(*args, **kwargs)
        with patch.object(engine, '_execute_role_step', side_effect=interrupt):
            self.run_inline(calls, prompt='功能块验证', request_id='stable-repair')
        pending = list(self.state()['chunk_repair_state'].values())[0]
        self.assertEqual(pending['repair_round'], 2)
        self.assertTrue(pending['pending'])
        # Exact same durable task/turn after restart. Do not call the first controller or spend another repair round.
        cfg = self.cfg
        role = dict(next(r for r in teams.active_roles(cfg) if r['id'] == 'builder'), action_mode='code')
        start = next(r for r in teams.active_roles(cfg) if r['id'] == 'lead')
        with patch.object(engine, '_should_call_archive_bridge', return_value=False):
            engine._run_dynamic_flow(self.board, self.sid, cfg, start, '功能块验证',
                turn_start_seq=self.state()['turn_start_seq'], root_req_id='new-resume-request', worker_executor=calls,
                resume_frame=dict(blocked_role=role, blocked_brief='本块测试', blocked_parallel_meta=dict(scope=['src/a.py'], slice='build'),
                                  blocked_routing_meta=dict(action_mode='code'), feedback_blocks=[]))
        saved = list(self.state()['chunk_repair_state'].values())
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]['repair_round'], 2)
        self.assertEqual(attempts, 3)
        self.assertNotIn('sensor', [c.args[0]['id'] for c in calls.call_args_list])
        self.assertEqual([e['meta']['repair_round'] for e in teams.list_ledger_entries(self.sid)
                          if e['meta'].get('kind') == 'chunk_self_repair_attempt'], [1, 2])

    def test_objective_count_does_not_use_gate_or_generic_worker_error(self):
        self.assertEqual(engine._objective_verification_outcome(dict(clean_reply='网关无法连接', reply_meta={'worker_error': True})), '')
        self.assertEqual(engine._objective_verification_outcome(dict(clean_reply='待验证', reply_meta={'step_status': 'failed'})), 'failed')
        self.assertEqual(engine._objective_verification_outcome(dict(reply_meta={'structured_verification':
            dict(command='make test', exit_code=1, failed_count=1)})), 'failed')
        self.assertEqual(engine._objective_verification_outcome(dict(reply_meta={'structured_verification':
            dict(command='make test', exit_code=0, passed_count=3)})), 'passed')

    def test_real_mcp_attempt_failure_preserves_dag_downstream_until_final_receipt(self):
        for green in (True, False):
            self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True))
            issued = False
            attempts = 0
            def invoke(name, payload):
                env = engine.runtime_bridge.current_control_env()
                response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], name, payload)
                self.assertTrue(response.get('ok'), response)
            def worker(role, prompt, instr):
                nonlocal issued, attempts
                if role['id'] == 'lead':
                    if issued: return ('已核对回执。<tower-no-proposal/>', None)
                    issued = True
                    invoke('tower_dispatch_tasks', {'tasks': [
                        dict(id='build', target_role='builder', task_kind='code', side_effect_class='local_isolated_write',
                             scope_paths=['src/a.py'], brief='定向测试'),
                        dict(id='check', target_role='sensor', task_kind='ops', side_effect_class='read_only_idempotent',
                             brief='检查产物', depends_on=['build'])]})
                    return ('已派出功能块', None)
                if role['id'] == 'builder':
                    attempts += 1
                    success = green and attempts > 1
                    invoke('tower_submit_result', dict(status='ok' if success else 'failed', summary='测试通过' if success else '测试失败',
                        verification=dict(command='make test', exit_code=0 if success else 1, passed_count=1 if success else 0,
                                          failed_count=0 if success else 1)))
                    return ('测试通过' if success else '测试失败', None)
                invoke('tower_submit_result', dict(status='ok', summary='产物检查通过'))
                return ('产物检查通过', None)
            calls = Mock(side_effect=worker)
            self.run_inline(calls, prompt='完成功能块', request_id='mcp-chunk-' + str(green))
            ids = [c.args[0]['id'] for c in calls.call_args_list]
            self.assertEqual(attempts, 2 if green else 3)
            self.assertEqual(ids.count('sensor'), 1 if green else 0, ids)
            stats = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'dag_execution_summary'][-1]
            self.assertEqual(stats['canceled_count'], 0 if green else 1)

    def test_real_mcp_dag_leaf_accounting_zero_and_one_repair(self):
        for repairs in (0, 1):
            green = True
            self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True))
            issued = False
            attempts = 0
            def invoke(name, payload):
                env = engine.runtime_bridge.current_control_env()
                response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], name, payload)
                self.assertTrue(response.get('ok'), response)
            def worker(role, prompt, instr):
                nonlocal issued, attempts
                if role['id'] == 'lead':
                    if issued: return ('已核对回执。<tower-no-proposal/>', None)
                    issued = True
                    invoke('tower_dispatch_tasks', {'tasks': [
                        dict(id='build', target_role='builder', task_kind='code', side_effect_class='local_isolated_write',
                             scope_paths=['src/a.py'], brief='定向测试'),
                        dict(id='check', target_role='sensor', task_kind='ops', side_effect_class='read_only_idempotent',
                             brief='检查产物', depends_on=['build'])]})
                    return ('已派出功能块', None)
                if role['id'] == 'builder':
                    attempts += 1
                    success = attempts > repairs
                    invoke('tower_submit_result', dict(status='ok' if success else 'failed', summary='测试通过' if success else '测试失败',
                        verification=dict(command='make test', exit_code=0 if success else 1, passed_count=1 if success else 0,
                                          failed_count=0 if success else 1)))
                    return ('测试通过' if success else '测试失败', None)
                invoke('tower_submit_result', dict(status='ok', summary='产物检查通过'))
                return ('产物检查通过', None)
            calls = Mock(side_effect=worker)
            original_telemetry = engine.runtime_bridge._extract_node_telemetry
            def telemetry(*args):
                return dict(original_telemetry(*args), duration_ms=100, input_tokens=30,
                            cached_input_tokens=10, output_tokens=5)
            with patch.object(engine.runtime_bridge, '_extract_node_telemetry', side_effect=telemetry):
                self.run_inline(calls, prompt='完成功能块', request_id='mcp-chunk-' + str(repairs))
            ids = [c.args[0]['id'] for c in calls.call_args_list]
            self.assertEqual(attempts, repairs + 1)
            self.assertEqual(ids.count('sensor'), 1 if green else 0, ids)
            stats = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'dag_execution_summary'][-1]
            self.assertEqual(stats['canceled_count'], 0 if green else 1)

            with closing(engine.runtime_bridge._store()) as store:
                run_id = engine.runtime_bridge._latest_run(store, self.sid).run_id
                nodes = store.list_nodes(run_id)
                leaves = [n for n in nodes if n.parent_node_id]
                self.assertEqual(len(leaves), repairs + 1)
                self.assertEqual(sum(n.input_tokens for n in leaves), 30 * (repairs + 1))
                self.assertEqual(sum(n.duration_ms for n in leaves), 100 * (repairs + 1))
                parents = [n for n in nodes if any(child.parent_node_id == n.node_id for child in leaves)]
                self.assertEqual(len(parents), 1)
                self.assertEqual(parents[0].status.value, 'completed')
                for key in ('duration_ms', 'input_tokens', 'cached_input_tokens', 'output_tokens'):
                    self.assertEqual(getattr(parents[0], key), 0)
                    self.assertEqual(sum(getattr(n, key) for n in nodes),
                                     sum(getattr(n, key) for n in nodes if n not in parents))
                self.assertFalse(any(n.status.value == 'running' for n in nodes))

    def test_real_mcp_non_dag_dispatch_parent_settles_without_duplicate_telemetry(self):
        self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True,
                                 auto_steward_handoff=False))
        issued = False
        def invoke(name, payload):
            env = engine.runtime_bridge.current_control_env()
            response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], name, payload)
            self.assertTrue(response['ok'], response)
        def worker(role, prompt, instruction):
            nonlocal issued
            if role['id'] == 'lead':
                if issued: return '核对完成。<tower-no-proposal/>', None
                issued = True
                invoke('tower_dispatch_tasks', dict(tasks=[dict(id='single', target_role='builder',
                    task_kind='code', side_effect_class='local_isolated_write', brief='实现',
                    scope_paths=['src/a.py'])]))
                return '已派单', None
            invoke('tower_submit_result', dict(status='ok', summary='通过',
                verifications=[dict(command='test', exit_code=0)]))
            return '当前通过', None
        self.run_inline(worker, prompt='实现')
        with closing(engine.runtime_bridge._store()) as store:
            nodes = store.list_nodes(engine.runtime_bridge._latest_run(store, self.sid).run_id)
            leaves = [n for n in nodes if n.parent_node_id]
            self.assertEqual(len(leaves), 1)
            parent = store.get_node(leaves[0].parent_node_id)
            self.assertEqual(parent.status.value, 'completed')
            self.assertEqual(parent.input_tokens, 0)
            self.assertEqual(parent.duration_ms, 0)
            self.assertFalse(any(n.status.value == 'running' for n in nodes))

    def test_blocking_alert_survives_new_clean_job_until_original_resolved(self):
        self.install_config(self.flat_runtime_config())
        self.install_blocking_alert()
        teams.update_team_state(self.sid, async_review_state=dict(status='clean', job_id='new-clean', findings=[]))
        self.assertEqual(engine._blocking_async_review(self.sid)['alert_id'], 'p1-proof')
        teams.resolve_async_review_alert(self.sid, 'p1-proof', status='fix_dispatched')
        self.assertTrue(engine._blocking_async_review(self.sid))
        teams.resolve_async_review_alert(self.sid, 'p1-proof', status='resolved')
        self.assertFalse(engine._blocking_async_review(self.sid))

    def test_cow_repair_runs_in_same_isolated_slice_and_applies_only_green_changes(self):
        import subprocess
        for variant in ('green', 'outside'):
            self.install_config(dict(self.flat_runtime_config(), orchestration_cow_enabled=True))
            def git(*args):
                subprocess.run(['git', *args], cwd=self.workspace, check=True, capture_output=True)
            git('init')
            git('config', 'user.email', 'test@example.com')
            git('config', 'user.name', 'test')
            git('add', '.')
            git('commit', '--allow-empty', '-m', 'baseline')
            issued = False
            attempt_dirs = []
            def worker(role, prompt, instr):
                nonlocal issued
                if role['id'] == 'lead':
                    if issued: return ('已核对。<tower-no-proposal/>', None)
                    issued = True
                    return ('<tower-delegate to="builder" id="build" mode="code" scope="src/a.py">块内测试</tower-delegate>\n'
                            '<tower-delegate to="sensor" id="other" mode="code" scope="src/b.py">另一个功能块</tower-delegate>\n'
                            '<tower-delegate to="sensor" id="check" mode="ops" depends_on="build,other">检查</tower-delegate>', None)
                if role['id'] == 'builder':
                    cwd = role['_orch_cwd']
                    self.assertNotEqual(Path(cwd).resolve(), self.workspace.resolve())
                    attempt_dirs.append(cwd)
                    target = Path(cwd) / 'src/a.py'
                    target.parent.mkdir(exist_ok=True)
                    target.write_text('value = %d' % len(attempt_dirs))
                    if variant == 'outside': (Path(cwd) / 'outside.py').write_text('bad = True')
                    return ('测试失败 FAILED (failures=1)' if len(attempt_dirs) == 1 else 'Ran 1 test in 0.01s OK', None)
                if role.get('action_mode') == 'code':
                    target = Path(role['_orch_cwd']) / 'src/b.py'
                    target.parent.mkdir(exist_ok=True)
                    target.write_text('value = True')
                return ('检查通过', None)
            calls = Mock(side_effect=worker)
            self.run_inline(calls, prompt='测试隔离功能块')
            self.assertEqual(len(attempt_dirs), 2 if variant == 'green' else 1)
            self.assertEqual(len(set(attempt_dirs)), 1)
            self.assertEqual((self.workspace / 'src/a.py').exists(), variant == 'green')
            self.assertFalse((self.workspace / 'outside.py').exists())
            self.assertEqual(sum(c.args[0].get('action_mode') == 'ops' for c in calls.call_args_list), 1 if variant == 'green' else 0)
            if (self.workspace / 'src/a.py').exists(): (self.workspace / 'src/a.py').unlink()


class ControlledScopeE2ETests(RuntimeSandbox, unittest.TestCase):
    """Production control wrapper, SQLite, DAG and CoW; only host execution is fake."""

    def install_controlled(self, **options):
        cfg = RuntimeE2ETests.flat_runtime_config(self)
        cfg.update(orchestration_control_enabled=True, entry_role_pinned=True,
                   auto_steward_handoff=False, **options)
        self.install_config(cfg)
        self.assertTrue(self.cfg['orchestration_control_enabled'])

    def flow(self, worker, request):
        return engine._run_dynamic_flow(self.board, self.sid, self.cfg,
            next(r for r in teams.active_roles(self.cfg) if r['id'] == 'lead'),
            '完成功能块', user_goal='完成功能块', turn_start_seq=0,
            root_req_id=request, stop_event=threading.Event(), worker_executor=worker)

    def assert_control(self, role):
        env = engine.runtime_bridge.current_control_env()
        self.assertTrue(env['TOWER_TEAM_STEP_TOKEN'])
        self.assertTrue(env['TOWER_TEAM_RUN_ID'])
        with closing(engine.runtime_bridge._store()) as store:
            node = store.get_node(env['TOWER_TEAM_NODE_ID'])
            self.assertEqual(node.run_id, env['TOWER_TEAM_RUN_ID'])
            self.assertEqual(node.role_id, role['id'])
        return node

    def test_repair_restart_and_same_turn_retry_keep_budget_and_isolate_nodes(self):
        for dag in (False, True):
            for interrupted_round in (1, 2):
                with self.subTest(dag=dag, interrupted_round=interrupted_round):
                    self.install_controlled()
                    issued, resumed, attempts = False, False, []
                    old_nodes = []
                    def worker(role, prompt, instruction):
                        nonlocal issued
                        node = self.assert_control(role)
                        if role['id'] == 'lead':
                            if issued:
                                return '完成收口。<tower-no-proposal/>', None
                            issued = True
                            return ('<tower-delegate to="builder" ' + ('id="build" ' if dag else '') +
                                'mode="code" scope="src/a.py">实现并测试</tower-delegate>' +
                                ('<tower-delegate to="sensor" id="check" mode="ops" depends_on="build">检查产物</tower-delegate>' if dag else ''), None)
                        if role['id'] == 'sensor':
                            return '检查通过。', None
                        state = self.state().get('chunk_repair_state') or {}
                        reserved = next(iter(state.values()), {}).get('repair_round', 0)
                        attempts.append((resumed, reserved, node))
                        if not resumed and reserved == interrupted_round:
                            raise engine._ServiceShutdownInterrupt('模拟重启')
                        if resumed:
                            self.assertIn('块内有界自修', prompt)
                            return ('Ran 3 tests in 0.01s OK' if interrupted_round == 1 else
                                    '测试失败 FAILED (failures=1)'), None
                        return '测试失败 FAILED (failures=1)', None
                    with self.assertRaises(engine._ServiceShutdownInterrupt):
                        self.flow(worker, 'before-restart')
                    saved = deepcopy(self.state()['chunk_repair_state'])
                    self.assertEqual(len(saved), 1)
                    key, budget = next(iter(saved.items()))
                    self.assertTrue(budget['pending'])
                    self.assertEqual(budget['repair_round'], interrupted_round)
                    with closing(engine.runtime_bridge._store()) as store:
                        old_nodes = [store.get_node(n.node_id).to_dict() for _, _, n in attempts]
                    resumed, issued = True, False
                    self.flow(worker, 'after-restart')
                    final = self.state()['chunk_repair_state'][key]
                    self.assertEqual(final['repair_round'], interrupted_round)
                    self.assertFalse(final['pending'])
                    self.assertEqual(final['result']['reply_meta']['chunk_repair_exhausted'], interrupted_round == 2)
                    retry_nodes = [n for is_retry, _, n in attempts if is_retry]
                    self.assertEqual(len(retry_nodes), 1)
                    retry = retry_nodes[0]
                    self.assertNotIn(retry.node_id, [n['node_id'] for n in old_nodes])
                    self.assertNotEqual(retry.run_id, old_nodes[-1]['run_id'])
                    self.assertEqual(retry.idempotency_key, f'{key}:repair:{interrupted_round}')
                    self.assertEqual(retry.idempotency_key, old_nodes[-1]['idempotency_key'])
                    with closing(engine.runtime_bridge._store()) as store:
                        for old in old_nodes:
                            current = store.get_node(old['node_id']).to_dict()
                            # Supersession may cancel interrupted work, never rerun or complete it.
                            self.assertEqual(current['started_at'], old['started_at'])
                            self.assertEqual(current['run_id'], old['run_id'])
                            self.assertEqual(current['receipt'], old['receipt'])
                            if old['status'] != 'running':
                                self.assertEqual(current['status'], old['status'])
                            else:
                                self.assertIn(current['status'], ('running', 'canceled'))
                    self.assertNotIn('invalid node scope', json.dumps(teams.list_ledger_entries(self.sid)))

    def test_controlled_post_verify_green_and_failures_cancel_and_wake_owner(self):
        for variant in ('green', 'revise', 'write'):
            with self.subTest(variant=variant):
                self.install_controlled()
                calls = []
                def worker(role, prompt, instruction):
                    self.assert_control(role)
                    calls.append(role['id'])
                    if role['id'] == 'sensor':
                        if variant == 'write':
                            (self.workspace / 'outside.py').write_text('value = 1')
                        if variant == 'revise':
                            return '<tower-verdict status="REVISE">核验失败</tower-verdict>', None
                    return '核验通过，完成收口。<tower-no-proposal/>', None
                self.run_inline(worker, prompt='部署回执', record_user_entry=False, request_id='controlled-post-' + variant,
                    user_meta=dict(internal_worktree_task='post_deploy_continue', batch_state='settled',
                        handoff_role_id='lead', post_verify_auto_close=True, post_verify=[
                            dict(id='a', to='sensor', mode='review' if variant == 'revise' else 'ops', brief='接口验收'),
                            dict(id='b', to='sensor', mode='ops', brief='下游验收', depends_on=['a'])]))
                stats = [e['meta'] for e in teams.list_ledger_entries(self.sid)
                         if e['meta'].get('kind') == 'post_deploy_verify_chain'][-1]
                self.assertEqual(stats['all_green'], variant == 'green')
                self.assertEqual(stats['auto_closed'], variant == 'green')
                self.assertEqual(calls.count('sensor'), 2 if variant == 'green' else 1)
                self.assertEqual(calls[-1], 'builder' if variant == 'green' else 'lead')
                run_id = self.sid + ':post-verify:controlled-post-' + variant
                with closing(engine.runtime_bridge._store()) as store:
                    self.assertEqual(store.get_node(run_id + ':b').status.value,
                                     'completed' if variant == 'green' else 'canceled')
                    self.assertIn('result', store.get_node(run_id + ':a').receipt.outputs)
                self.assertNotIn('invalid node scope', json.dumps(teams.list_ledger_entries(self.sid)))
                (self.workspace / 'outside.py').unlink(missing_ok=True)

    def test_post_verify_restart_reuses_exact_prior_outputs_for_downstream(self):
        self.install_controlled()
        payload = dict(batch_state='settled', handoff_role_id='lead', post_verify_auto_close=True,
            post_verify=[dict(id='a', to='sensor', mode='ops', brief='先验'),
                         dict(id='b', to='sensor', mode='ops', brief='后验', depends_on=['a'])])
        restarted, calls = False, []
        def worker(role, prompt, instruction):
            self.assert_control(role)
            calls.append(instruction)
            if instruction == '后验':
                if not restarted:
                    raise engine._ServiceShutdownInterrupt('模拟重启')
                self.assertIn('先验独有原始证据', prompt)
                self.assertIn('node_receipt', prompt)
            return '先验独有原始证据，核验通过。', None
        def run():
            return engine._run_post_deploy_verify_chain(self.board, self.sid, self.cfg,
                teams.active_roles(self.cfg), '部署回执', payload, request_id='same-request',
                turn_start_seq=0, stop_event=threading.Event(), worker_executor=worker)
        with self.assertRaises(engine._ServiceShutdownInterrupt):
            run()
        nid = self.sid + ':post-verify:same-request:a'
        with closing(engine.runtime_bridge._store()) as store:
            before = store.get_node(nid).to_dict()
            self.assertIn('先验独有原始证据', before['receipt']['outputs']['result']['clean_reply'])
        recovery = engine.runtime_bridge.evaluate_restart_recovery(self.sid, {},
            dict(id='sensor', permission_mode='read_only'))
        self.assertTrue(recovery['safe_to_resume'])
        restarted = True
        outcome = run()
        self.assertTrue(outcome[0], outcome)
        self.assertEqual(calls.count('先验'), 1)
        self.assertEqual(calls.count('后验'), 2)
        with closing(engine.runtime_bridge._store()) as store:
            self.assertEqual(store.get_node(nid).to_dict(), before)

    def test_parallel_cow_absolute_evidence_accepts_inside_and_cancels_outside(self):
        for variant in ('workspace', 'slice', 'observed_workspace', 'observed_slice', 'outside_scope', 'outside_workspace', 'temporary_log', 'shared_sibling', 'local_sibling', 'tool_sibling'):
            with self.subTest(variant=variant):
                self.install_controlled(orchestration_cow_enabled=True)
                for name in ('src', 'tests'):
                    (self.workspace / name).mkdir(exist_ok=True)
                for name in ('a', 'b'):
                    (self.workspace / f'src/{name}.py').write_text('value = 0\n')
                def git(*args):
                    subprocess.run(['git', '-C', str(self.workspace), *args], check=True, capture_output=True)
                git('init', '-q')
                git('add', '.')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-qm', 'baseline')
                issued, calls, results, slice_dirs = False, [], [], []
                def worker(role, prompt, instruction):
                    nonlocal issued
                    self.assert_control(role)
                    calls.append((role['id'], role.get('action_mode')))
                    if role['id'] == 'lead':
                        if issued:
                            return '已核对回执。<tower-no-proposal/>', None
                        issued = True
                        return ('<tower-delegate to="builder" id="a" mode="code" scope="src/a.py">块一</tower-delegate>'
                            '<tower-delegate to="sensor" id="b" mode="code" scope="src/b.py">块二</tower-delegate>'
                            '<tower-delegate to="sensor" id="c" mode="ops" depends_on="a,b">合龙检查</tower-delegate>'), None
                    if role.get('action_mode') == 'code':
                        cwd = Path(role['_orch_cwd'])
                        slice_dirs.append(str(cwd))
                        self.assertNotEqual(cwd, self.workspace)
                        name = 'a' if role['id'] == 'builder' else 'b'
                        (cwd / f'src/{name}.py').write_text('value = 1\n')
                        (cwd / 'tests').mkdir(exist_ok=True)
                        (cwd / f'tests/test_{name}.py').write_text('pass\n')
                    return 'Ran 3 tests in 0.01s OK', None
                original = engine._execute_role_step
                def evidence(*args, **kwargs):
                    result = original(*args, **kwargs)
                    role = args[3]
                    if role.get('action_mode') == 'code':
                        name = 'a' if role['id'] == 'builder' else 'b'
                        root = Path(role['_orch_cwd']) if 'slice' in variant else self.workspace
                        paths = [str(root / f'src/{name}.py'), str(root / f'tests/test_{name}.py')]
                        if role['id'] == 'builder' and variant == 'outside_scope':
                            paths.append(str(self.workspace / 'src/forbidden.py'))
                            result['reply_meta'].update(structured_step_status='blocked',
                                structured_verifications=[dict(command='test blocked', exit_code=1)])
                        if role['id'] == 'builder' and variant == 'outside_workspace':
                            paths.append('/outside-workspace/forbidden.py')
                        if variant == 'temporary_log':
                            paths.append('/tmp/tower-debug.log')
                        if variant == 'shared_sibling':
                            result['external_changed_files'] = [str(self.workspace / ('src/b.py' if name == 'a' else 'src/a.py'))]
                        if name == 'a' and variant == 'local_sibling':
                            paths.append(str(Path(role['_orch_cwd']) / 'src/b.py'))
                        if name == 'a' and variant == 'tool_sibling':
                            result['reply_meta']['boundary_observed_files'] = [str(self.workspace / 'src/b.py')]
                        # This fixture root lives under tmp: explicit boundary evidence
                        # must remain visible even when ordinary temporary paths are filtered.
                        if variant.startswith('observed') or variant == 'outside_scope':
                            result['reply_meta']['boundary_observed_files'] = paths
                        else:
                            result['changed_files'] = paths
                        results.append(result)
                    return result
                with patch.object(engine, '_execute_role_step', side_effect=evidence):
                    self.flow(worker, 'cow-' + variant)
                bad = variant.startswith('outside') or variant in ('local_sibling', 'tool_sibling')
                self.assertEqual(sum(mode == 'ops' for _, mode in calls), 0 if bad else 1, (calls, [r['reply_meta'] for r in results]))
                violations = [r['reply_meta'].get('chunk_boundary_violation') for r in results]
                self.assertEqual(any(violations), bad, violations)
                if variant == 'temporary_log':
                    self.assertTrue(any('/tmp/tower-debug.log' in r.get('changed_files', []) for r in results))
                    self.assertFalse(any(violations), violations)
                if variant.startswith('outside'):
                    self.assertTrue(any('forbidden.py' in str(v) for v in violations))
                if variant == 'outside_scope':
                    offender = next(r for r in results if r['reply_meta'].get('chunk_boundary_violation'))
                    self.assertEqual(offender['reply_meta']['step_status'], 'failed')
                    self.assertFalse(offender['reply_meta'].get('chunk_blocked'))
                self.assertEqual(len(slice_dirs), 2)
                self.assertTrue(all(not Path(p).exists() for p in slice_dirs))
                stats = [e['meta'] for e in teams.list_ledger_entries(self.sid)
                         if e['meta'].get('kind') == 'dag_execution_summary'][-1]
                self.assertEqual(stats['canceled_count'], 1 if bad else 0)
                self.assertNotIn('invalid node scope', json.dumps(teams.list_ledger_entries(self.sid)))
                for p in (self.workspace / 'tests').glob('test_*.py'):
                    p.unlink()


class StageTwoRuntimeE2ETests(RuntimeSandbox, unittest.TestCase):
    flat_runtime_config = MilestoneEngineE2ETests.flat_runtime_config

    def test_real_dispatch_and_machine_wait_execute_in_either_order(self):
        for kind in ('async_watch', 'probe'):
            for wait_first in (False, True):
                self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True,
                                         auto_steward_handoff=False))
                issued = False
                def invoke(name, payload):
                    env = engine.runtime_bridge.current_control_env()
                    response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], name, payload)
                    self.assertTrue(response['ok'], response)
                    return response
                def worker(role, prompt, instruction):
                    nonlocal issued
                    if role['id'] == 'lead':
                        if issued: return '已核对真实回执。<tower-no-proposal/>', None
                        issued = True
                        calls = [('tower_dispatch_tasks', dict(tasks=[
                            dict(id='first', target_role='sensor', task_kind='ops', side_effect_class='read_only_idempotent', brief='读取第一项'),
                            dict(id='second', target_role='sensor', task_kind='ops', side_effect_class='read_only_idempotent', brief='读取第二项', depends_on=['first'])])),
                            ('tower_wait_or_confirm', dict(kind=kind, summary='wait', **({'watch_id': 'job'} if kind == 'async_watch'
                                else {'probe_command': 'test -f ready'})))]
                        if wait_first: calls.reverse()
                        for name, payload in calls:
                            response = invoke(name, payload)
                            if name == 'tower_dispatch_tasks':
                                self.assertEqual(response['dispatch_state'], 'queued_not_started')
                                self.assertEqual(len(response['ready_node_ids']), 1)
                        return '已受理，继续执行', None
                    invoke('tower_submit_result', dict(status='ok', summary='读取完成'))
                    return '读取完成', None
                calls = Mock(side_effect=worker)
                self.run_inline(calls, prompt='只读核查两项并回传', request_id=f'wait-exchange-{kind}-{wait_first}')
                ids = [c.args[0]['id'] for c in calls.call_args_list]
                self.assertEqual(ids.count('sensor'), 2, ids)
                self.assertEqual(ids[-1], 'lead')
                self.assertEqual((teams.get_team_session(self.sid)['state']).get('checkpoint'), None)

    def test_machine_wait_then_design_confirm_reaches_human_checkpoint(self):
        self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True,
                                 auto_steward_handoff=False))
        def worker(role, prompt, instruction):
            env = engine.runtime_bridge.current_control_env()
            for payload in (dict(kind='async_watch', watch_id='job', summary='machine'),
                            dict(kind='design_confirm', summary='human decision')):
                response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_wait_or_confirm', payload)
                self.assertTrue(response['ok'], response)
            return '需要人工决策', None
        calls = Mock(side_effect=worker)
        self.run_inline(calls, prompt='讨论待确认选择', request_id='machine-then-human')
        cp = teams.get_team_session(self.sid)['state'].get('checkpoint') or {}
        self.assertEqual(cp.get('kind'), 'design_confirm', cp)
        self.assertEqual(cp.get('summary'), 'human decision')

    def test_structured_failures_and_blockers_have_distinct_repair_semantics(self):
        for verification in (dict(exit_code=1), dict(failed_count=1)):
            self.assertEqual(engine._objective_verification_outcome(dict(verification=verification)), 'failed')
            self.assertEqual(engine._objective_verification_outcome(dict(verification=verification, reply_meta=dict(step_status='blocked'))), '')
            for status in ('blocked', 'waiting', 'canceled', 'cancelled'):
                result = dict(reply_meta=dict(structured_step_status=status, step_status='failed',
                              structured_verifications=[verification]))
                self.assertEqual(engine._objective_verification_outcome(result), '')
                self.assertTrue(engine._chunk_repair_excluded(result))
        self.assertEqual(engine._objective_verification_outcome(dict(status='failed')), 'failed')
        self.assertEqual(engine._objective_verification_outcome(dict(verification=dict(exit_code=0))), '')
        self.assertEqual(engine._objective_verification_outcome(dict(verification=dict(exit_code=0, passed_count=1))), 'passed')
        for result in (dict(reply_meta=dict(step_status='blocked')), dict(worker_error=True), dict(reply_meta=dict(worker_error=True))):
            self.assertTrue(engine._chunk_repair_excluded(result))
        self.assertEqual(engine._objective_verification_outcome(dict(reply_meta=dict(step_status='failed', worker_error=True))), '')

    def test_blocked_or_infrastructure_failure_never_spends_repair_budget(self):
        for variant in ('blocked', 'blocked_exit', 'blocked_structured', 'repair_blocked', 'worker_error', 'failed', 'exit', 'failed_count'):
            with self.subTest(variant=variant):
                self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False))
                issued, attempts, results = False, [], []
                def worker(role, prompt, instruction):
                    nonlocal issued
                    if role['id'] == 'lead':
                        if issued: return '已处理回执。<tower-no-proposal/>', None
                        issued = True
                        return ('<tower-delegate to="builder" id="a" mode="code" scope="src/a.py">实现本块</tower-delegate>'
                                '<tower-delegate to="sensor" id="check" mode="ops" depends_on="a">检查</tower-delegate>'), None
                    if role['id'] == 'builder':
                        attempts.append(prompt)
                        return ('需继续处理本块' if len(attempts) == 1 else 'Ran 1 test in 0.01s OK'), None
                    return '检查通过', None
                original = engine._execute_role_step
                def evidence(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[3]['id'] == 'builder':
                        if len(attempts) == 1 or variant == 'repair_blocked':
                            meta = result['reply_meta']
                            if variant.startswith('blocked'): meta['step_status'] = 'blocked'
                            elif variant == 'worker_error': meta.update(step_status='failed', worker_error=True)
                            elif variant == 'failed': meta['step_status'] = 'failed'
                            if variant in ('blocked_exit', 'exit'): meta['structured_verification'] = dict(exit_code=1)
                            if variant == 'failed_count': meta['structured_verification'] = dict(failed_count=1)
                            if variant == 'blocked_structured' or (variant == 'repair_blocked' and len(attempts) > 1):
                                meta.update(structured_step_status='blocked', step_status='failed',
                                            structured_verifications=[dict(command='test block', exit_code=1, failed_count=1)])
                            elif variant == 'repair_blocked':
                                meta.update(structured_step_status='ok', structured_verifications=[dict(command='test block', exit_code=1)])
                        results.append(result)
                    return result
                with patch.object(engine, '_execute_role_step', side_effect=evidence):
                    self.run_inline(worker, prompt='实现本块', request_id='structured-' + variant)
                blocked = variant.startswith('blocked')
                self.assertEqual(len(attempts), 1 if blocked or variant == 'worker_error' else 2)
                self.assertFalse(any(r['reply_meta'].get('chunk_boundary_violation') for r in results))
                if blocked:
                    self.assertTrue(results[0]['reply_meta']['chunk_blocked'])
                    self.assertEqual(results[0]['reply_meta']['step_status'], 'blocked')
                    self.assertEqual(results[0]['reply_meta']['repair_round'], 0)
                else:
                    self.assertEqual(results[-1]['reply_meta']['repair_round'], 0 if variant == 'worker_error' else 1)
                if variant == 'repair_blocked':
                    self.assertTrue(results[-1]['reply_meta']['chunk_blocked'])
                    self.assertEqual(results[-1]['reply_meta']['step_status'], 'blocked')
                if blocked or variant == 'repair_blocked':
                    entries = teams.list_ledger_entries(self.sid)
                    self.assertFalse(any(e.get('role_id') == 'sensor' and e['entry_kind'] == 'role_reply' for e in entries))

    def test_shared_dag_excludes_unrelated_siblings_but_keeps_own_tool_writes(self):
        for variant in ('sibling', 'temporary', 'self_outside'):
            with self.subTest(variant=variant):
                self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False, orchestration_cow_enabled=False))
                issued, calls, results = False, [], []
                def worker(role, prompt, instruction):
                    nonlocal issued
                    calls.append((role['id'], role.get('action_mode')))
                    if role['id'] == 'lead':
                        if issued: return '核对完成。<tower-no-proposal/>', None
                        issued = True
                        return ('<tower-delegate to="builder" id="a" mode="code" scope="src/a.py">块一</tower-delegate>'
                                '<tower-delegate to="sensor" id="b" mode="code" scope="src/b.py">块二</tower-delegate>'
                                '<tower-delegate to="sensor" id="c" mode="ops" depends_on="a,b">下游验收</tower-delegate>'), None
                    return 'Ran 1 test in 0.01s OK', None
                original = engine._execute_role_step
                def evidence(*args, **kwargs):
                    # The engine receives no mock worker, emulating the live shared
                    # workspace; only the host call is replaced with a fake executor.
                    kwargs['worker_executor'] = worker
                    result = original(*args, **kwargs)
                    if args[3].get('action_mode') == 'code':
                        own = 'src/a.py' if args[3]['id'] == 'builder' else 'src/b.py'
                        other = 'src/b.py' if args[3]['id'] == 'builder' else 'src/a.py'
                        result['changed_files'] = [own, other]
                        result['reply_meta']['changed_files'] = [own, other]
                        result['reply_meta']['scoped_changed_files'] = [own, other]
                        result['reply_meta']['boundary_observed_files'] = [own] + (
                            [other] if variant == 'self_outside' and args[3]['id'] == 'builder' else
                            ['/tmp/check.log', '.ui-audit/result.json'] if variant == 'temporary' else [])
                        results.append(result)
                    return result
                with patch.object(engine, '_execute_role_step', side_effect=evidence):
                    self.run_inline(None, prompt='共享功能块', request_id='shared-' + variant)
                bad = variant == 'self_outside'
                self.assertEqual(any(r['reply_meta'].get('chunk_boundary_violation') for r in results), bad, results)
                self.assertEqual(sum(mode == 'ops' for _, mode in calls), 0 if bad else 1, calls)
                stats = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'dag_execution_summary'][-1]
                self.assertEqual(stats['canceled_count'], 1 if bad else 0)

    def test_third_dag_slice_commit_keeps_prior_authorized_writes_out_of_its_boundary(self):
        self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True,
                                 orchestration_cow_enabled=False, auto_steward_handoff=False))
        issued, results = False, []
        def invoke(name, arguments):
            env = engine.runtime_bridge.current_control_env()
            response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], name, arguments)
            self.assertTrue(response['ok'], response)
        def worker(role, prompt, instruction):
            nonlocal issued
            if role['id'] == 'lead':
                if issued: return '已核对。<tower-no-proposal/>', None
                issued = True
                invoke('tower_publish_spec', dict(essence='three slices', invariants=['scopes'],
                    root_cause_or_exception='contract', file_boundaries=['src/a.py', 'src/b.py', 'src/c.py'],
                    verify_commands=['test all']))
                invoke('tower_dispatch_tasks', dict(tasks=[
                    dict(id=key, target_role='builder' if key == 'a' else 'sensor',
                         task_kind='code', side_effect_class='local_isolated_write',
                         brief=key, scope_paths=['src/' + key + '.py'],
                         depends_on=[] if key in ('a', 'b') else ['a', 'b'])
                    for key in ('a', 'b', 'c')]))
                return '已派单', None
            target = self.workspace / ('src/' + instruction + '.py')
            target.parent.mkdir(exist_ok=True)
            target.write_text('value = 1')
            invoke('tower_submit_result', dict(status='ok', summary='通过',
                verifications=[dict(command='test ' + instruction, exit_code=0)]))
            return '当前通过', None
        original = engine._execute_role_step
        def evidence(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[4] == 'c':
                result['changed_files'] = ['src/a.py', 'src/b.py', 'src/c.py']
                result['reply_meta']['commit_deltas'] = [dict(files=['src/a.py', 'src/b.py', 'src/c.py'])]
                results.append(result)
            return result
        with patch.object(engine, '_execute_role_step', side_effect=evidence):
            self.run_inline(worker, prompt='实现三块', request_id='third-commit')
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]['reply_meta'].get('chunk_boundary_violation'), results)
        stats = [e['meta'] for e in teams.list_ledger_entries(self.sid)
                 if e['meta'].get('kind') == 'dag_execution_summary'][-1]
        self.assertEqual(stats['canceled_count'], 0)
        with closing(engine.runtime_bridge._store()) as store:
            nodes = store.list_nodes(engine.runtime_bridge._latest_run(store, self.sid).run_id)
            self.assertFalse(any(n.status.value in ('failed', 'running') for n in nodes))

    def test_multiple_waves_delay_handoff_and_persist_each_gate_on_existing_handoff(self):
        self.install_config(self.flat_runtime_config())
        lead_count, steward_count = 0, 0
        spec = '<tower-spec>' + json.dumps(dict(file_boundaries=['src/a.py', 'src/b.py'], verify_commands=['run integration'])) + '</tower-spec>'
        def worker(role, prompt, instruction):
            nonlocal lead_count, steward_count
            if role.get('_execution_steward_active'):
                steward_count += 1
                self.assertTrue(self.state()['last_auto_steward_gate']['allowed'])
                return 'run integration: Ran 2 tests in 0.01s OK', None
            if role['id'] == 'lead':
                lead_count += 1
                if lead_count == 2:
                    diag = self.state()['last_auto_steward_gate']
                    self.assertEqual(diag['reason'], 'incomplete_spec_boundaries')
                    self.assertEqual(diag['uncovered_boundaries'], ['src/b.py'])
                    self.assertFalse(self.state().get('execution_steward'))
                name = 'a' if lead_count == 1 else 'b'
                return ((spec if lead_count == 1 else '') + '<tower-delegate to="builder" mode="code" scope="src/' + name + '.py">实现本块</tower-delegate>'), None
            return 'Ran 1 test in 0.01s OK', None
        self.run_inline(worker, prompt='分两波完成')
        self.assertEqual((lead_count, steward_count), (2, 1))
        diagnostics = [e['meta']['auto_steward_gate'] for e in teams.list_ledger_entries(self.sid) if 'auto_steward_gate' in e['meta']]
        self.assertEqual([d['allowed'] for d in diagnostics], [False, True])
        self.assertIsNone(self.state().get('active_locked_spec'))

    def test_structured_sources_and_previous_proposal_all_reach_steward(self):
        from tatai.core.orchestration.contracts import RunRecord
        for source in ('published', 'blackboard', 'wave', 'proposal'):
            with self.subTest(source=source):
                self.install_config(self.flat_runtime_config())
                spec = dict(file_boundaries=['src/a.py'], verify_commands=['run integration'])
                if source == 'published':
                    with closing(engine.runtime_bridge._store()) as store:
                        store.create_run(RunRecord('published-' + self.sid, self.sid, spec=spec))
                if source == 'blackboard':
                    with closing(engine.runtime_bridge._store()) as store:
                        engine.runtime_bridge.context_store.update_blackboard(store, self.sid,
                            dict(contracts=['boundary: src/a.py'], constraints=['verify: run integration']))
                if source == 'proposal':
                    first = Mock(return_value=('<tower-spec>' + json.dumps(spec) + '</tower-spec>等待开工。<tower-design-confirm/>', None))
                    self.run_inline(first, prompt='先给方案', request_id='proposal-only')
                    self.assertEqual(self.state()['active_locked_spec']['text'], json.dumps(spec))
                issued, stewards = False, []
                def worker(role, prompt, instruction):
                    nonlocal issued
                    if role.get('_execution_steward_active'):
                        stewards.append(role['id'])
                        self.assertIn('run integration', prompt)
                        return 'run integration: Ran 1 test in 0.01s OK', None
                    if role['id'] == 'lead':
                        if issued: return '已核对。<tower-no-proposal/>', None
                        issued = True
                        return ('<tower-delegate to="builder" mode="code" scope="src/a.py"' +
                                (' verify_cmd="run integration"' if source == 'wave' else '') + '>开发功能块</tower-delegate>'), None
                    return 'Ran 1 test in 0.01s OK', None
                self.run_inline(worker, prompt='按方案开工', request_id='open-' + source)
                self.assertEqual(len(stewards), 1)
                self.assertEqual(self.state()['last_auto_steward_gate']['spec_source'],
                                 dict(published='published_spec', blackboard='blackboard', wave='wave_delegations', proposal='locked_spec')[source])
                self.assertIsNone(self.state().get('active_locked_spec'))

    def test_bridge_exposes_published_spec_and_preserves_dispatch_verify_commands(self):
        from types import SimpleNamespace
        from tatai.core.orchestration.contracts import RunRecord
        self.install_config(self.flat_runtime_config())
        spec = dict(file_boundaries=['src/a.py'], verify_commands=['run integration'])
        with closing(engine.runtime_bridge._store()) as store:
            store.create_run(RunRecord('bridge-' + self.sid, self.sid, spec=spec))
        self.assertEqual(engine.runtime_bridge.get_blackboard_context(self.sid)['published_spec'], spec)
        task = dict(task_kind='code', brief='实现本块', side_effect_class='local_isolated_write',
                    scope_paths=['src/a.py'], verify_commands=['run integration'], target_role='builder')
        intent = SimpleNamespace(kind=SimpleNamespace(value='dispatch'), run_id='bridge-' + self.sid,
                                 payload=dict(tasks=[task], task_keys=['a'], task_nodes=dict(a='node-a')))
        result = engine.runtime_bridge.project_control_intents([intent], self.cfg)
        self.assertEqual(result['dag_nodes'][0]['delegation'][6]['verify_commands'], ['run integration'])

    def test_mcp_published_contract_and_dispatch_commands_reach_auto_handoff(self):
        self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True))
        issued, stewards = False, []
        def invoke(name, arguments):
            env = engine.runtime_bridge.current_control_env()
            response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], name, arguments)
            self.assertTrue(response['ok'], response)
        def worker(role, prompt, instruction):
            nonlocal issued
            if role.get('_execution_steward_active'):
                stewards.append(role['id'])
                self.assertIn('run integration', prompt)
                return 'run integration; run block: Ran 1 test in 0.01s OK', None
            if role['id'] == 'lead' and not issued:
                issued = True
                invoke('tower_publish_spec', dict(essence='独立功能块', invariants=['限定源码范围'],
                    root_cause_or_exception='结构化契约直通', file_boundaries=['src/a.py'], verify_commands=['run integration']))
                invoke('tower_dispatch_tasks', dict(tasks=[dict(id='build', target_role='builder',
                    task_kind='code', side_effect_class='local_isolated_write', brief='实现本块',
                    scope_paths=['src/a.py'], verify_commands=['run block'])]))
                return '契约已锁定，执行功能块。', None
            if role['id'] == 'lead': return '已核对回执。<tower-no-proposal/>', None
            invoke('tower_submit_result', dict(status='ok', summary='本块测试通过',
                verification=dict(command='run block', exit_code=0, passed_count=1)))
            return 'Ran 1 test in 0.01s OK', None
        self.run_inline(worker, prompt='按契约完成')
        self.assertEqual(len(stewards), 1)
        diag = self.state()['last_auto_steward_gate']
        self.assertTrue(diag['allowed'])
        self.assertEqual(diag['spec_source'], 'published_spec')
        self.assertEqual(diag['verify_cmd_count'], 1)

    def test_mcp_steward_multi_receipts_close_without_reawakening_senior(self):
        self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True))
        issued, stewards = False, []
        def invoke(name, arguments):
            env = engine.runtime_bridge.current_control_env()
            response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], name, arguments)
            self.assertTrue(response['ok'], response)
        def worker(role, prompt, instruction):
            nonlocal issued
            if role.get('_execution_steward_active'):
                stewards.append(role['id'])
                self.assertIn('run integration', prompt)
                invoke('tower_submit_result', dict(status='ok', summary='核验完成',
                    verifications=[dict(command='run integration', exit_code=0),
                                   dict(command='run block', exit_code=0)]))
                return '此前扩展回归超时仍保留，当前核验完成。', None
            if role['id'] == 'lead' and not issued:
                issued = True
                invoke('tower_publish_spec', dict(essence='独立功能块', invariants=['限定源码范围'],
                    root_cause_or_exception='结构化契约直通', file_boundaries=['src/a.py'], verify_commands=['run integration']))
                invoke('tower_dispatch_tasks', dict(tasks=[dict(id='build', target_role='builder',
                    task_kind='code', side_effect_class='local_isolated_write', brief='实现本块',
                    scope_paths=['src/a.py'], verify_commands=['run block'])]))
                return '契约已锁定，执行功能块。', None
            if role['id'] == 'lead': return '已核对回执。<tower-no-proposal/>', None
            invoke('tower_submit_result', dict(status='ok', summary='本块测试通过',
                verification=dict(command='run block', exit_code=0, passed_count=1)))
            return 'Ran 1 test in 0.01s OK', None
        calls = Mock(side_effect=worker)
        self.run_inline(calls, prompt='按契约完成')
        self.assertEqual(sum(c.args[0]['id'] == 'lead' for c in calls.call_args_list), 1)
        self.assertFalse(any(e['meta'].get('kind') == 'steward_re_escalation'
                             for e in teams.list_ledger_entries(self.sid)))
        self.assertEqual(len(stewards), 1)
        diag = self.state()['last_auto_steward_gate']
        self.assertTrue(diag['allowed'])
        self.assertEqual(diag['spec_source'], 'published_spec')
        self.assertEqual(diag['verify_cmd_count'], 1)

    def test_completed_published_task_cannot_supply_contract_to_new_task(self):
        self.test_mcp_published_contract_and_dispatch_commands_reach_auto_handoff()
        epoch = self.state().get('spec_epoch_at')
        self.assertGreater(epoch, 0)
        self.assertIsNone(self.state().get('active_locked_spec'))
        old_context = engine.runtime_bridge.get_blackboard_context(self.sid)
        self.assertTrue(old_context['blackboard']['contracts'])
        self.assertFalse(any(item.startswith('boundary:') for item in old_context['blackboard']['contracts']))
        self.assertFalse(any(item.startswith('verify:') for item in old_context['blackboard']['constraints']))
        self.assertIsNone(engine.runtime_bridge.get_blackboard_context(
            self.sid, min_spec_updated_at=epoch)['published_spec'])
        issued, stewards = False, []
        def worker(role, prompt, instruction):
            nonlocal issued
            if role.get('_execution_steward_active'):
                stewards.append(role['id'])
                return '不应继承旧契约。', None
            if role['id'] == 'lead' and not issued:
                issued = True
                env = engine.runtime_bridge.current_control_env()
                response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'],
                    'tower_update_blackboard', dict(decisions=['task 2 decision']))
                self.assertTrue(response['ok'], response)
                self.assertGreater(response['blackboard']['updated_at'], epoch)
                self.assertFalse(response['blackboard']['constraints'])
                return '<tower-delegate to="builder" mode="code" scope="src/new.py">新的独立任务</tower-delegate>', None
            return 'Ran 1 test in 0.01s OK <tower-no-proposal/>', None
        self.run_inline(worker, prompt='开始不同的新任务', request_id='new-task')
        self.assertEqual(stewards, [])
        diag = self.state()['last_auto_steward_gate']
        self.assertEqual(diag['spec_source'], 'wave_delegations')
        self.assertEqual(diag['verify_cmd_count'], 0)
        self.assertIn('missing_verify_commands', diag['blocking_reasons'])

    def test_published_proposal_and_synced_board_remain_available_across_turns(self):
        cfg = dict(self.flat_runtime_config(), orchestration_control_enabled=True)
        cfg['roles'] = [dict(role, level='3-1') if role['id'] == 'lead' else role for role in cfg['roles']]
        self.install_config(cfg)
        def proposal(role, prompt, instruction):
            env = engine.runtime_bridge.current_control_env()
            response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_publish_spec',
                dict(essence='待确认功能块', invariants=['限定源码范围'], root_cause_or_exception='方案契约',
                     file_boundaries=['src/a.py'], verify_commands=['run proposal integration']))
            self.assertTrue(response['ok'], response)
            return ('<tower-spec>' + json.dumps(dict(file_boundaries=['src/a.py'],
                    verify_commands=['run proposal integration'])) + '</tower-spec><tower-design-confirm/>请确认方案。'), None
        self.run_inline(proposal, prompt='先给方案', request_id='published-proposal')
        self.assertTrue(self.state().get('last_turn_was_proposal'))
        self.assertFalse(self.state().get('spec_epoch_at'))
        context = engine.runtime_bridge.get_blackboard_context(self.sid)
        self.assertTrue(self.state()['active_locked_spec']['text'])
        self.assertTrue(context['blackboard']['constraints'])
        issued, stewards = False, []
        def worker(role, prompt, instruction):
            nonlocal issued
            if role.get('_execution_steward_active'):
                stewards.append(role['id'])
                self.assertIn('run proposal integration', prompt)
                return 'Ran 1 test in 0.01s OK', None
            if role['id'] == 'lead' and not issued:
                issued = True
                return '<tower-delegate to="builder" mode="code" scope="src/a.py">按确认方案开发</tower-delegate>', None
            return 'Ran 1 test in 0.01s OK <tower-no-proposal/>', None
        self.run_inline(worker, prompt='确认，按方案开工', request_id='confirm-published-proposal')
        self.assertEqual(stewards, ['builder'])
        self.assertEqual(self.state()['last_auto_steward_gate']['spec_source'], 'locked_spec')

    def test_new_proposal_after_completed_task_retains_only_new_contract(self):
        self.test_mcp_published_contract_and_dispatch_commands_reach_auto_handoff()
        epoch = self.state()['spec_epoch_at']
        cfg = deepcopy(self.cfg)
        cfg['roles'] = [dict(role, level='3-1') if role['id'] == 'lead' else role for role in cfg['roles']]
        teams.update_team_session_config(self.sid, cfg)
        spec = dict(essence='task 2', invariants=['new invariant'], root_cause_or_exception='new task',
                    file_boundaries=['src/new.py'], verify_commands=['run new integration'])
        def proposal(role, prompt, instruction):
            env = engine.runtime_bridge.current_control_env()
            response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], 'tower_publish_spec', spec)
            self.assertTrue(response['ok'], response)
            return '新任务方案请确认。', None
        self.run_inline(proposal, prompt='新任务先给方案', request_id='new-proposal')
        self.assertTrue(self.state()['last_turn_was_proposal'])
        self.assertEqual(self.state()['spec_epoch_at'], epoch)
        board = engine.runtime_bridge.get_blackboard_context(self.sid)['blackboard']
        self.assertEqual([item for item in board['contracts'] if item.startswith('boundary:')], ['boundary: src/new.py'])
        self.assertEqual(board['constraints'], ['verify: run new integration'])
        issued, stewards = False, []
        def implement(role, prompt, instruction):
            nonlocal issued
            if role.get('_execution_steward_active'):
                stewards.append(role['id'])
                contract = self.state()['execution_steward']
                self.assertEqual(contract['file_boundaries'], ['src/new.py'])
                self.assertEqual(contract['verify_commands'], ['run new integration'])
                self.assertTrue(self.state()['last_auto_steward_gate']['allowed'])
                self.assertNotIn('incomplete_spec_boundaries', self.state()['last_auto_steward_gate']['blocking_reasons'])
                return 'run new integration: Ran 1 test in 0.01s OK', None
            if role['id'] == 'lead' and not issued:
                issued = True
                return '<tower-delegate to="builder" mode="code" scope="src/new.py">实现任务 2</tower-delegate>', None
            if role['id'] == 'builder':
                target = self.workspace / 'src/new.py'
                target.parent.mkdir(exist_ok=True)
                target.write_text('value = 2\n')
            return 'Ran 1 test in 0.01s OK <tower-no-proposal/>', None
        self.run_inline(implement, prompt='确认，按新方案开工', request_id='implement-new-proposal')
        self.assertEqual(stewards, ['builder'])
        self.assertIsNone(self.state().get('active_locked_spec'))
        settled = engine.runtime_bridge.get_blackboard_context(self.sid)['blackboard']
        self.assertFalse(settled['constraints'])
        self.assertFalse(any(item.startswith('boundary:') for item in settled['contracts']))

    def test_same_turn_authorized_prior_commit_is_not_current_chunk_write(self):
        self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False))
        (self.workspace / 'src').mkdir(exist_ok=True)
        (self.workspace / 'src/a.py').write_text('a=0')
        (self.workspace / 'src/b.py').write_text('b=0')
        def git(*args):
            subprocess.run(['git', '-C', str(self.workspace), *args], check=True, capture_output=True)
        git('init', '-q'); git('add', '.')
        git('-c', 'user.name=Test', '-c', 'user.email=test@local', 'commit', '-qm', 'baseline')
        leads, results = [], []
        def worker(role, prompt, instruction):
            if role['id'] == 'lead':
                leads.append(True)
                if len(leads) == 1:
                    return '<tower-delegate to="builder" mode="code" scope="src/a.py">块一</tower-delegate>', None
                if len(leads) == 2:
                    return '<tower-delegate to="builder" mode="code" scope="src/b.py">块二</tower-delegate>', None
                return '完成。<tower-no-proposal/>', None
            target = 'src/a.py' if instruction.startswith('块一') else 'src/b.py'
            (self.workspace / target).write_text(target + '=1')
            git('add', '.'); git('-c', 'user.name=Test', '-c', 'user.email=test@local', 'commit', '-qm', target)
            return 'Ran 1 test in 0.01s OK', None
        original = engine._execute_role_step
        def execute(*args, **kw):
            result = original(*args, **kw)
            if args[3]['id'] == 'builder':
                if args[4].startswith('块二'):
                    result.setdefault('commit_deltas', []).append(dict(files=['src/a.py']))
                    result['changed_files'].append('src/a.py')
                results.append(result)
            return result
        with patch.object(engine, '_execute_role_step', side_effect=execute):
            self.run_inline(worker, prompt='分两波完成')
        self.assertEqual(len(results), 2)
        self.assertFalse(any(r['reply_meta'].get('chunk_boundary_violation') for r in results))

    def test_explicit_steward_blocked_or_failed_returns_to_senior_immediately(self):
        for status in ('blocked', 'failed'):
            with self.subTest(status=status):
                self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False))
                teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder',
                    granted_by='lead', handoff_id='explicit', file_boundaries=['src/a.py'], rework_failures=0),
                    sticky_role_id='builder', sticky_role_source='steward_handoff')
                calls = []
                def worker(role, prompt, instruction):
                    calls.append(role['id'])
                    return ('依赖待处理' if role['id'] == 'builder' else '原主控完成。<tower-no-proposal/>'), None
                original = engine._execute_role_step
                def execute(*args, **kw):
                    result = original(*args, **kw)
                    if args[3]['id'] == 'builder': result['reply_meta']['structured_step_status'] = status
                    return result
                with patch.object(engine, '_execute_role_step', side_effect=execute):
                    self.run_inline(worker, prompt='继续', record_user_entry=False)
                self.assertEqual(calls[:2], ['builder', 'lead'])
                events = [e for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'steward_re_escalation']
                self.assertIn('显式声明', events[-1]['meta']['reason'])

    def test_steward_upstream_dispatch_and_spec_return_context_without_children(self):
        for variant in ('grantor', 'coordinator', 'reason', 'spec'):
            with self.subTest(variant=variant):
                self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False))
                teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder',
                    granted_by='lead' if variant != 'grantor' else 'sensor', handoff_id='authority',
                    file_boundaries=['src/a.py'], spec_text='old locked'),
                    sticky_role_id='builder', sticky_role_source='steward_handoff',
                    active_locked_spec=dict(text='old locked'))
                calls, prompts = [], []
                def worker(role, prompt, instruction):
                    calls.append(role['id'])
                    if role['id'] == 'builder':
                        if variant == 'spec':
                            return '<tower-spec>new unauthorized contract</tower-spec>request context', None
                        target = 'sensor' if variant == 'grantor' else 'lead'
                        return ('<tower-delegate to="' + target + '"' +
                                (' escalation_reason="authority"' if variant == 'reason' else '') +
                                '>upstream context</tower-delegate>request context'), None
                    prompts.append(prompt)
                    self.assertIsNone(self.state().get('execution_steward'))
                    return '已接回。<tower-no-proposal/>', None
                with patch.object(engine.runtime_bridge, 'cancel_dispatch_nodes', wraps=engine.runtime_bridge.cancel_dispatch_nodes) as cancel:
                    self.run_inline(worker, prompt='继续', record_user_entry=False)
                self.assertEqual(calls[:2], ['builder', 'sensor' if variant == 'grantor' else 'lead'])
                self.assertTrue(any(c.kwargs.get('reason') == 'steward_re_escalation' for c in cancel.call_args_list))
                self.assertIn('new unauthorized contract' if variant == 'spec' else 'upstream context', prompts[0])
                self.assertFalse(any(e['entry_kind'] == 'spec' and e['role_id'] == 'builder'
                                     for e in teams.list_ledger_entries(self.sid)))

    def test_new_senior_spec_invalidates_old_steward_and_stale_run_contract(self):
        cfg = dict(self.flat_runtime_config(), auto_steward_handoff=False)
        self.install_config(cfg)
        teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead'),
                                active_locked_spec=dict(text='old locked'))
        original = engine._execute_role_step
        captured = []
        def worker(role, prompt, instruction):
            return '<tower-spec>new locked</tower-spec><tower-design-confirm/>请确认', None
        def execute(*args, **kw):
            result = original(*args, **kw)
            captured.append(self.state().copy())
            return result
        with patch.object(engine, '_execute_role_step', side_effect=execute):
            self.run_inline(worker, prompt='新方案', request_id='new-spec')
        self.assertIsNone(captured[0].get('execution_steward'))
        self.assertEqual(self.state()['active_locked_spec']['text'], 'new locked')
        # A current-turn contract must outrank a published contract from an old run.
        self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=True))
        issued = False
        contracts = []
        original_resolve = runtime.resolve_steward_contract
        def resolve(**kw):
            contracts.append(kw)
            return original_resolve(**kw)
        def dispatch(role, prompt, instruction):
            nonlocal issued
            if role['id'] == 'lead' and not issued:
                issued = True
                return ('<tower-spec>' + json.dumps(dict(file_boundaries=['src/a.py'], verify_commands=['test new'])) +
                        '</tower-spec><tower-delegate to="builder" mode="code" scope="src/a.py">开发</tower-delegate>'), None
            return 'Ran 1 test in 0.01s OK <tower-no-proposal/>', None
        with patch.object(engine.runtime_bridge, 'get_blackboard_context', return_value=dict(
                published_spec=dict(file_boundaries=['old.py'], verify_commands=['test old']),
                published_spec_from_current_run=False)), patch.object(runtime, 'resolve_steward_contract', side_effect=resolve):
            self.run_inline(dispatch, prompt='新契约开工', request_id='stale-run')
        current = [c for c in contracts if 'test new' in c.get('locked_spec', '')]
        self.assertTrue(current)
        self.assertTrue(all(c.get('published_spec') is None for c in current))

    def test_flat_cow_keeps_green_sibling_and_discards_blocked_evidence(self):
        for indexed in (False, True):
            with self.subTest(indexed=indexed):
                self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False,
                                         orchestration_cow_enabled=True))
                for name in ('a', 'b'):
                    target = self.workspace / ('src/' + name + '.py')
                    target.parent.mkdir(exist_ok=True)
                    target.write_text('value = 0')
                def git(*args):
                    subprocess.run(['git', '-C', str(self.workspace), *args], check=True, capture_output=True)
                git('init', '-q'); git('add', '.')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-qm', 'baseline')
                issued, results = False, []
                def worker(role, prompt, instruction):
                    nonlocal issued
                    if role['id'] == 'lead':
                        if issued: return '已处理。<tower-no-proposal/>', None
                        issued = True
                        return ('<tower-delegate to="builder" mode="code" scope="src/a.py">独立绿片</tower-delegate>'
                                '<tower-delegate to="sensor" mode="code" scope="src/b.py">独立阻塞片</tower-delegate>'), None
                    name = 'a' if role['id'] == 'builder' else 'b'
                    (Path(role['_orch_cwd']) / ('src/' + name + '.py')).write_text('value = 1')
                    return 'Ran 1 test in 0.01s OK', None
                original = engine._execute_role_step
                def execute(*args, **kw):
                    result = original(*args, **kw)
                    if args[3]['id'] in ('builder', 'sensor'):
                        if args[3]['id'] == 'sensor':
                            result['reply_meta'].update(structured_step_status='blocked', step_status='blocked',
                                structured_verifications=[dict(command='test blocked', exit_code=1)])
                        results.append((args[3]['id'], result))
                    return result
                legacy = engine.runtime_bridge.finalize_parallel_write_slices
                def finalize(plan, *, apply=True, apply_indices=None):
                    if apply_indices is None: return legacy(plan, apply=apply)
                    all_slices = plan.get('slices') or []
                    selected = dict(plan, slices=[all_slices[i] for i in apply_indices], owned_root=False)
                    try:
                        integration = legacy(selected, apply=apply)
                    finally:
                        legacy(dict(plan, slices=[v for i, v in enumerate(all_slices) if i not in apply_indices]), apply=False)
                    files = [[] for _ in all_slices]
                    for i, paths in zip(apply_indices, integration.get('slice_changed_files') or []): files[i] = paths
                    return dict(integration, applied_indices=apply_indices, slice_changed_files=files)
                with patch.object(engine, '_execute_role_step', side_effect=execute), \
                        patch.object(engine.runtime_bridge, 'finalize_parallel_write_slices', new=finalize if indexed else legacy):
                    self.run_inline(worker, prompt='并发独立块', request_id='selective-' + str(indexed))
                self.assertEqual((self.workspace / 'src/a.py').read_text(), 'value = 1')
                self.assertEqual((self.workspace / 'src/b.py').read_text(), 'value = 0')
                green = next(r for role, r in results if role == 'builder')
                blocked = next(r for role, r in results if role == 'sensor')
                self.assertIn('src/a.py', green['changed_files'])
                self.assertEqual(blocked['changed_files'], [])
                self.assertEqual(blocked['reply_meta']['changed_files'], [])
                self.assertTrue(blocked['reply_meta']['cow_slice_discarded'])

    def test_real_git_large_history_commit_preserves_physical_attribution(self):
        for variant in ('unchanged', 'one_byte', 'clean_write', 'rollback'):
            with self.subTest(variant=variant):
                self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False,
                                         orchestration_cow_enabled=False))
                def git(*args):
                    return subprocess.run(['git', *args], cwd=self.workspace, check=True,
                                          capture_output=True, text=True).stdout.strip()
                git('init'); git('config', 'user.email', 'test@example.com'); git('config', 'user.name', 'Test')
                historical = ['src/prior%02d.py' % n for n in range(25)]
                current = ['src/current1.py', 'src/current2.py']
                (self.workspace / 'src').mkdir(exist_ok=True)
                for path in historical + current:
                    (self.workspace / path).write_text('base')
                git('add', '.'); git('commit', '-m', 'baseline')
                for path in historical: (self.workspace / path).write_text('prior')
                target = historical[-1]
                if variant == 'clean_write':
                    git('add', target); git('commit', '-m', 'prior clean')
                captured = []
                def worker(role, prompt, instruction):
                    for path in current: (self.workspace / path).write_text('current')
                    if variant == 'one_byte': (self.workspace / target).write_text('Prior')
                    if variant == 'clean_write': (self.workspace / target).write_text('Prior')
                    if variant == 'rollback': (self.workspace / target).write_text('base')
                    git('add', '.'); git('commit', '-m', 'uniform')
                    return '完成本块，Ran 2 tests in 0.01s OK', None
                original = engine._execute_role_step
                def evidence(*args, **kwargs):
                    result = original(*args, **kwargs)
                    captured.append(result)
                    return result
                with patch.object(engine, '_execute_role_step', side_effect=evidence), \
                        patch.object(engine, '_snapshot_non_git_workspace', return_value={}):
                    engine._execute_role_step(self.board, self.sid, self.cfg,
                        dict(next(r for r in teams.active_roles(self.cfg) if r['id'] == 'builder'), action_mode='code'),
                        '当前块', worker_executor=worker, scope_paths=current, stop_event=threading.Event())
                self.assertTrue(captured)
                result = captured[0]
                observed = engine._chunk_boundary_evidence(result, repair_cwd=str(self.workspace),
                    gate_cwd=str(self.workspace), isolated_slice=True, sibling_scopes=[], uncommitted=[],
                    prior_written_files=historical, contract_boundaries=historical + current)
                violations = runtime.detect_steward_boundary_violation(observed, current, cwd=str(self.workspace))
                self.assertEqual(bool(violations), variant != 'unchanged', result)
                self.assertGreater(len(result.get('committed_files') or []), 20)
                if variant != 'unchanged':
                    self.assertIn(target, [p.removesuffix(engine._DELETION_SUFFIX)
                                           for p in result['reply_meta']['disk_diff_files']])

    def test_non_steward_ops_blocked_returns_to_entry_and_code_still_escalates(self):
        for mode, issue in (('ops', 'blocked'), ('research', 'blocked'), ('review', 'blocked'),
                            ('code', 'blocked'), ('code', 'chunk_boundary_violation'),
                            ('code', 'contract_conflict')):
            with self.subTest(mode=mode, issue=issue):
                cfg = dict(self.flat_runtime_config(), entry_role='builder', auto_steward_handoff=False,
                           orchestration_cow_enabled=False)
                cfg['roles'] = [dict(r, can_delegate=True) if r['id'] == 'builder' else r for r in cfg['roles']]
                self.install_config(cfg)
                issued, calls = False, []
                def worker(role, prompt, instruction):
                    nonlocal issued
                    calls.append((role['id'], prompt))
                    if role['id'] == 'builder' and not issued:
                        issued = True
                        return ('<tower-delegate to="sensor" mode="' + mode +
                                '" scope="src/a.py">执行子任务</tower-delegate>'), None
                    return '回执已收到。<tower-no-proposal/>', None
                original = engine._execute_role_step
                def evidence(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[3]['id'] == 'sensor':
                        result['reply_meta'].update(step_status='blocked', action_mode=mode)
                        if issue != 'blocked': result['reply_meta'][issue] = True
                    return result
                with patch.object(engine, '_execute_role_step', side_effect=evidence):
                    self.run_inline(worker, prompt='普通任务')
                escalations = [e for e in teams.list_ledger_entries(self.sid)
                               if e['meta'].get('kind') == 'chunk_repair_escalation']
                if mode == 'code':
                    self.assertTrue(escalations, calls)
                    self.assertIn('编码块契约异常', escalations[-1]['text'])
                    self.assertNotIn('授权已撤销', escalations[-1]['text'])
                else:
                    self.assertFalse(escalations, calls)
                    self.assertEqual(calls[-1][0], 'builder', calls)
                    self.assertFalse(any(r == 'lead' for r, _ in calls), calls)

    def test_active_steward_ops_blocked_revokes_with_explicit_reason(self):
        cfg = dict(self.flat_runtime_config(), auto_steward_handoff=False)
        cfg['roles'] = [dict(r, can_delegate=True) if r['id'] == 'builder' else r for r in cfg['roles']]
        self.install_config(cfg)
        teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead',
            handoff_id='ops-blocked', file_boundaries=['src/a.py'], spec_text='locked'),
            sticky_role_id='builder', sticky_role_source='steward_handoff')
        calls = []
        def worker(role, prompt, instruction):
            calls.append(role['id'])
            if role['id'] == 'builder':
                return '<tower-delegate to="sensor" mode="ops">浏览器核验</tower-delegate>', None
            return '已收到回执。<tower-no-proposal/>', None
        original = engine._execute_role_step
        def evidence(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[3]['id'] == 'sensor': result['reply_meta'].update(step_status='blocked', action_mode='ops')
            return result
        with patch.object(engine, '_execute_role_step', side_effect=evidence):
            self.run_inline(worker, prompt='继续执行', record_user_entry=False)
        entries = [e for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'steward_re_escalation']
        self.assertTrue(entries, calls)
        self.assertIn('子任务显式声明阻塞', entries[-1]['text'])
        self.assertEqual(calls[-1], 'lead')

    def test_blocked_chunk_revokes_active_steward_without_repair(self):
        self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False))
        teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead',
            handoff_id='blocked-test', file_boundaries=['src/a.py'], spec_text='locked', rework_failures=0),
            sticky_role_id='builder', sticky_role_source='steward_handoff')
        calls, attempts = [], []
        def worker(role, prompt, instruction):
            calls.append(role['id'])
            if role['id'] == 'builder':
                return '<tower-delegate to="sensor" mode="code" scope="src/a.py">本块执行</tower-delegate>', None
            if role['id'] == 'sensor':
                attempts.append(prompt)
                return '需等待上游范围外依赖', None
            self.assertIsNone(self.state().get('execution_steward'))
            return '原主控处理完成。<tower-no-proposal/>', None
        original = engine._execute_role_step
        def evidence(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[3]['id'] == 'sensor':
                result['reply_meta'].update(step_status='blocked', structured_verification=dict(exit_code=1))
            return result
        with patch.object(engine, '_execute_role_step', side_effect=evidence):
            self.run_inline(worker, prompt='继续执行', record_user_entry=False)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(calls[-1], 'lead')
        reescalations = [e for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'steward_re_escalation']
        self.assertTrue(reescalations)
        self.assertIn('auto_steward_gate', reescalations[-1]['meta'])

    def test_each_mock_repair_attempt_uses_its_own_snapshot_baseline(self):
        self.install_config(dict(self.flat_runtime_config(), auto_steward_handoff=False))
        issued, attempts, results = False, [], []
        def worker(role, prompt, instruction):
            nonlocal issued
            if role['id'] == 'lead':
                if issued: return '完成收口。<tower-no-proposal/>', None
                issued = True
                return '<tower-delegate to="builder" mode="code" scope="src/a.py">实现本块</tower-delegate>', None
            attempts.append(prompt)
            target = self.workspace / 'src/a.py'
            target.parent.mkdir(exist_ok=True)
            target.write_text('value = ' + str(len(attempts)))
            return ('测试失败 FAILED (failures=1)' if len(attempts) == 1 else 'Ran 1 test in 0.01s OK'), None
        original_commit, original_execute = engine._commit_role_reply, engine._execute_role_step
        def commit(*args, **kwargs):
            value = original_commit(*args, **kwargs)
            if args[2]['id'] == 'builder' and args[3]['reply_meta'].get('step_status') == 'failed':
                (self.workspace / 'historical.py').write_text('historical = True')
            return value
        def evidence(*args, **kwargs):
            result = original_execute(*args, **kwargs)
            if args[3]['id'] == 'builder': results.append(result)
            return result
        with patch.object(engine, '_commit_role_reply', side_effect=commit), patch.object(engine, '_execute_role_step', side_effect=evidence):
            self.run_inline(worker, prompt='实现本块')
        self.assertEqual(len(attempts), 2)
        self.assertFalse(any(r['reply_meta'].get('chunk_boundary_violation') for r in results))


class StewardOwnershipE2ETests(RuntimeSandbox, unittest.TestCase):
    flat_runtime_config = MilestoneEngineE2ETests.flat_runtime_config

    def invoke(self, name, arguments):
        env = engine.runtime_bridge.current_control_env()
        result = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'], name, arguments)
        self.assertTrue(result['ok'], result)

    def managed_checkout(self, *, managed=True):
        from tatai.web.handlers import worktree
        record = dict(managed_by_tower=managed, worktree_path=str(self.workspace), repo_root=str(self.workspace),
                      status='active', meta={}, branch_name='isolated', session_id=self.sid, host='codex')
        self.enterContext(patch.object(worktree, 'bound_worktree', return_value=record))
        self.enterContext(patch.object(worktree, 'worktree_deploy_prompt', return_value=''))
        self.enterContext(patch.object(worktree, 'prepare_post_deploy_report_wait', return_value=False))
        return record

    def test_long_mult_wave_spec_keeps_controller_for_second_wave(self):
        for control in ({'remaining_waves': ['second']}, {'return_to_coordinator': True}):
            self.install_config(self.flat_runtime_config())
            leads, stewards = [], []
            payload = dict(essence='说明' * 3000, file_boundaries=['src/a.py'],
                           verify_commands=['run integration'], slices=[dict(scope=['src/a.py'], verify_cmd='run block')],
                           **control)
            def worker(role, prompt, instruction):
                if role.get('_execution_steward_active'):
                    stewards.append(role['id'])
                    return 'run integration: Ran 1 test in 0.01s OK', None
                if role['id'] == 'lead':
                    leads.append(instruction)
                    if len(leads) == 1:
                        return ('<tower-spec>' + json.dumps(payload) + '</tower-spec>'
                                '<tower-delegate to="builder" mode="code" scope="src/a.py">第一波</tower-delegate>'), None
                    self.assertIn('pending_waves_remaining', self.state()['last_auto_steward_gate']['blocking_reasons'])
                    if len(leads) == 2:
                        saved = json.loads(teams.latest_turn_spec(self.sid))
                        self.assertEqual(saved['slices'], payload['slices'])
                        return '<tower-delegate to="builder" mode="code" scope="src/a.py">第二波</tower-delegate>', None
                    return '两波已完成。<tower-no-proposal/>', None
                target = self.workspace / 'src/a.py'
                target.parent.mkdir(exist_ok=True)
                target.write_text(instruction)
                return 'run block: Ran 1 test in 0.01s OK', None
            self.run_inline(worker, prompt='完成两波', request_id='waves-' + next(iter(control)))
            self.assertEqual(len(leads), 3)
            self.assertFalse(stewards)

    def test_corrupt_locked_spec_never_falls_back_to_auto_steward(self):
        self.install_config(self.flat_runtime_config())
        calls = []
        def worker(role, prompt, instruction):
            calls.append(role['id'])
            if len(calls) == 1:
                return ('<tower-spec>{"file_boundaries": [</tower-spec>'
                        '<tower-delegate to="builder" mode="code" scope="src/a.py" verify_cmd="run block">第一波</tower-delegate>'), None
            if role['id'] == 'lead':
                self.assertIn('unparseable_locked_spec', self.state()['last_auto_steward_gate']['blocking_reasons'])
                return '主控处理损坏契约。<tower-no-proposal/>', None
            return 'run block: Ran 1 test in 0.01s OK', None
        self.run_inline(worker, prompt='执行契约')
        self.assertEqual(calls, ['lead', 'builder', 'lead'])

    def run_ownership_case(self, *, explicit=False, delivery=False, managed=True, automatic=True,
                           changes=True, head_change=False, missing_receipt=False):
        from tatai.web.handlers import worktree
        self.install_config(dict(self.flat_runtime_config(), orchestration_control_enabled=True))
        self.managed_checkout(managed=managed)
        self.enterContext(patch.object(worktree, '_auto_merge_enabled', return_value=automatic))
        self.enterContext(patch.object(worktree, '_auto_deploy_enabled', return_value=automatic))
        self.enterContext(patch.object(engine, '_maybe_schedule_async_code_review', return_value=None))
        calls, snapshots, audited = [], [], []
        def audit(*args, **kw):
            audited.append((args[3]['id'], args[4]['clean_reply']))
            self.assertNotIn('领班验绿', args[4]['clean_reply']) if not delivery and (explicit or automatic and managed and changes) else None
            return None
        self.enterContext(patch.object(engine, '_audit_closing_reply', side_effect=audit))
        self.enterContext(patch.object(engine, '_closing_deterministic_issue', return_value=False))
        def worker(role, prompt, instruction):
            calls.append((role['id'], bool(role.get('_execution_steward_active'))))
            if role.get('_execution_steward_active'):
                state = self.state()['execution_steward']
                self.assertEqual(state['gate_rejects'], 0)
                if not missing_receipt:
                    args = dict(status='ok', summary='领班验绿', verifications=[dict(command='run integration', exit_code=0)])
                    if explicit: args['return_to_coordinator'] = True
                    self.invoke('tower_submit_result', args)
                return '领班验绿。' + ('\n<tower-deploy-after-merge>交付</tower-deploy-after-merge>' if delivery else ''), None
            if role['id'] == 'lead':
                if len([r for r, active in calls if r == 'lead' and not active]) == 1:
                    self.invoke('tower_publish_spec', dict(essence='本波', invariants=['安全'], root_cause_or_exception='修复',
                        file_boundaries=['src/a.py'], verify_commands=['run integration']))
                    self.invoke('tower_dispatch_tasks', dict(tasks=[dict(id='build', target_role='builder', task_kind='code',
                        side_effect_class='local_isolated_write', brief='第一波', scope_paths=['src/a.py'], verify_commands=['run block'])]))
                    return '派单完成。', None
                self.assertIsNone(self.state().get('execution_steward'))
                target = self.workspace / 'src/a.py'
                target.parent.mkdir(exist_ok=True)
                target.write_text('value = 2\n')
                return '主控完成第二波并交付。\n<tower-deploy-after-merge>交付</tower-deploy-after-merge>', None
            if changes:
                target = self.workspace / 'src/a.py'
                target.parent.mkdir(exist_ok=True)
                target.write_text('value = 1')
            self.invoke('tower_submit_result', dict(status='ok', summary='块通过',
                verifications=[dict(command='run block', exit_code=0)]))
            return '块通过。', None
        original = engine._execute_role_step
        def execute(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[3].get('_execution_steward_active'):
                snapshots.append(result)
            return result
        if head_change:
            self.enterContext(patch.object(engine, '_git_head_sha', side_effect=lambda *a: 'after' if snapshots else 'before'))
        with patch.object(engine, '_execute_role_step', side_effect=execute):
            self.run_inline(worker, prompt='完成闭环')
        return calls, snapshots, audited

    def test_explicit_green_return_is_persisted_before_controller_reentry(self):
        calls, snapshots, audited = self.run_ownership_case(explicit=True)
        self.assertEqual([r for r, active in calls if r == 'lead'], ['lead', 'lead'])
        result = snapshots[0]
        self.assertTrue(result['reply_meta']['steward_return_to_coordinator'])
        self.assertTrue(result['reply_meta']['integration_verified'])
        self.assertTrue(result['reply_meta']['is_intermediate'])
        entry = next(e for e in teams.list_ledger_entries(self.sid) if e['seq'] == result['seq'])
        self.assertTrue(entry['meta']['integration_verified'])
        self.assertTrue(entry['meta']['is_intermediate'])
        self.assertFalse(any('领班验绿' in text for _, text in audited))

    def test_silent_steward_cannot_drop_managed_delivery_ownership(self):
        calls, snapshots, audited = self.run_ownership_case()
        self.assertEqual(len([r for r, active in calls if r == 'lead']), 2)
        self.assertEqual(sum(active for _, active in calls), 1)
        self.assertEqual((self.workspace / 'src/a.py').read_text(), 'value = 2\n')
        self.assertTrue(snapshots[0]['reply_meta']['is_intermediate'])
        entries = teams.list_ledger_entries(self.sid)
        self.assertTrue(any('自动交回原主控' in e['text'] for e in entries if e['entry_kind'] == 'handoff'))
        self.assertTrue(any('第二波' in e['text'] for e in entries if e['entry_kind'] == 'role_reply'))
        self.assertTrue(any('_worktree_deploy_control' in e['meta'] for e in entries), [(e['text'], e['meta']) for e in entries])

    def test_normal_steward_delivery_closes_without_extra_controller_hop(self):
        calls, snapshots, _ = self.run_ownership_case(delivery=True)
        self.assertEqual(len([r for r, active in calls if r == 'lead']), 1)
        self.assertEqual(sum(active for _, active in calls), 1)
        self.assertFalse(snapshots[0]['reply_meta']['is_intermediate'])

    def test_ownership_guard_preserves_unmanaged_disabled_and_no_change_turns(self):
        for options in (dict(managed=False), dict(automatic=False), dict(changes=False)):
            with self.subTest(options=options):
                calls, snapshots, _ = self.run_ownership_case(**options)
                self.assertEqual(len([r for r, active in calls if r == 'lead']), 1)
                self.assertFalse(snapshots[0]['reply_meta']['is_intermediate'])

    def test_baseline_and_head_change_also_preserve_delivery_ownership(self):
        for options in (dict(changes=False, head_change=True),):
            with self.subTest(options=options):
                calls, snapshots, _ = self.run_ownership_case(**options)
                self.assertEqual(len([r for r, active in calls if r == 'lead']), 2)
                self.assertTrue(snapshots[0]['reply_meta']['is_intermediate'])

    def test_recovered_baseline_writes_preserve_delivery_ownership(self):
        from tatai.web.handlers import worktree
        self.install_config(self.flat_runtime_config())
        self.managed_checkout()
        teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead',
            handoff_id='restart', file_boundaries=['src/a.py'], baseline_written_files=['src/a.py'],
            integration_verified=True, gate_rejects=0))
        calls = []
        def worker(role, prompt, instruction):
            calls.append(role['id'])
            return ('领班验绿。' if role['id'] == 'builder' else '主控已交付。<tower-merge-to-main />'), None
        with patch.object(worktree, '_auto_merge_enabled', return_value=True), \
                patch.object(worktree, '_auto_deploy_enabled', return_value=True), \
                patch.object(engine, '_audit_closing_reply', return_value=None), \
                patch.object(engine, '_closing_deterministic_issue', return_value=False):
            self.run_inline(worker, prompt='继续闭环', record_user_entry=False)
        self.assertEqual(calls, ['builder', 'lead'])
        reply = next(e for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'role_reply' and e['role_id'] == 'builder')
        self.assertTrue(reply['meta']['is_intermediate'])

    def test_explicit_return_without_verification_still_fails_closed(self):
        calls, snapshots, _ = self.run_ownership_case(explicit=True, missing_receipt=True)
        self.assertEqual(len([r for r, active in calls if r == 'lead']), 2)
        self.assertFalse(snapshots[0]['reply_meta']['integration_verified'])
        self.assertTrue(any('缺少合龙集成验收回执' in e['text'] for e in teams.list_ledger_entries(self.sid)))

    def test_historical_gate_rejects_do_not_revoke_new_steward_but_own_reject_does(self):
        for own in (False, True):
            self.install_config(self.flat_runtime_config())
            teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead',
                handoff_id='resume', file_boundaries=['src/a.py'], verify_commands=[], gate_rejects=0),
                final_gate_state=dict(status='reject', round=3))
            calls, rejects = [], []
            def worker(role, prompt, instruction):
                calls.append(role['id'])
                if role['id'] == 'builder':
                    self.assertEqual(self.state()['final_gate_state']['round'], 3)
                    self.assertEqual(self.state()['execution_steward']['gate_rejects'], 0)
                return '领班完成。' if role['id'] == 'builder' else '主控收口。<tower-no-proposal/>', None
            def audit(*args, **kw):
                if own and args[3]['id'] == 'builder' and not kw.get('deterministic_only'):
                    rejects.append(True)
                    return dict(gate_verdict='REJECT', summary='需返修', hard_issues=[], item_updates=[])
                return None
            with patch.object(engine, '_audit_closing_reply', side_effect=audit), \
                    patch.object(engine, '_closing_deterministic_issue', return_value=own), \
                    patch.object(engine, '_gate_rework_instruction', return_value='请返修'):
                self.run_inline(worker, prompt='继续当前任务', record_user_entry=False)
            self.assertEqual(calls, ['builder', 'lead'] if own else ['builder'])
            self.assertEqual(len(rejects), int(own))
            self.assertEqual(any(e['meta'].get('kind') == 'steward_re_escalation'
                                 for e in teams.list_ledger_entries(self.sid)), own)


class WiringEvidenceTests(unittest.TestCase):
    def test_physical_vs_shared_and_prior_commit_evidence(self):
        with __import__('tempfile').TemporaryDirectory() as tmp:
            gate, local = str(Path(tmp) / 'gate'), str(Path(tmp) / 'slice')
            base = dict(repair_cwd=local, gate_cwd=gate, isolated_slice=True,
                        sibling_scopes=['src/b.py'], uncommitted=[], prior_written_files=['src/b.py'],
                        contract_boundaries=['src/a.py', 'src/b.py'])
            def check(result, **extra):
                return engine._chunk_boundary_evidence(result, **dict(base, **extra))
            self.assertEqual(check(dict(external_changed_files=[gate + '/src/b.py'])), [])
            self.assertEqual(check(dict(changed_files=[local + '/src/b.py'])), ['src/b.py'])
            self.assertEqual(check(dict(reply_meta=dict(boundary_observed_files=[gate + '/src/b.py']),
                                        external_changed_files=[gate + '/src/b.py'])), ['src/b.py'])
            delta = dict(commit_deltas=[dict(worktree=gate, files=['src/b.py'])])
            self.assertEqual(check(delta), [])
            self.assertEqual(check(delta, uncommitted=['src/b.py']), ['src/b.py'])
            self.assertEqual(check(dict(delta, reply_meta={'disk_diff_files': ['src/b.py']})), ['src/b.py'])
            self.assertEqual(check(delta, prior_written_files=[]), ['src/b.py'])
            self.assertEqual(check(delta, contract_boundaries=['src/a.py']), ['src/b.py'])
            self.assertEqual(check(dict(changed_files=['src/b.py']), isolated_slice=False), [])
            self.assertEqual(check({}, isolated_slice=False, uncommitted=['src/b.py']), [])
            self.assertEqual(check(dict(changed_files=['src/b.py'],
                commit_deltas=[dict(files=['src/b.py'])])), [])
            self.assertEqual(check(dict(reply_meta=dict(boundary_observed_files=['src/b.py'])),
                                   isolated_slice=False), ['src/b.py'])

    def test_steward_equivalent_wrapper_requires_complete_success(self):
        locked = 'python3 -m unittest tests/test_a.py tests/test_b.py'
        actual = '/opt/bin/python3.14 -B scripts/run_isolated.py service tests/test_a.py tests/test_b.py'
        result = dict(reply_meta={'structured_step_status': 'ok', 'structured_verifications': [dict(command=actual, exit_code=0)]})
        self.assertEqual(engine._steward_verified_commands(result, [locked]), [locked])
        result['reply_meta']['structured_verifications'][0]['command'] += ' -k selected'
        self.assertEqual(engine._steward_verified_commands(result, [locked]), [])

    def test_structured_success_is_not_prose_failure_and_receipt_failures_win(self):
        result = dict(clean_reply='此前扩展回归超时仍保留', reply_meta=dict(
            structured_step_status='ok', structured_verifications=[
                dict(command='test a', exit_code=0), dict(command='test b', exit_code=0)]))
        self.assertEqual(engine._objective_verification_outcome(result), 'passed')
        self.assertEqual(engine._steward_verified_commands(result, ['test a && test b']), ['test a && test b'])
        result['reply_meta']['structured_verifications'][1]['exit_code'] = 1
        self.assertEqual(engine._objective_verification_outcome(result), 'failed')
        self.assertEqual(engine._steward_verified_commands(result, ['test a']), [])
        result['reply_meta']['structured_verifications'] = []
        self.assertEqual(engine._objective_verification_outcome(result), '')


class MilestoneTwoWiringE2ETests(RuntimeSandbox, unittest.TestCase):
    """Real control receipts and persisted nodes, with only the host mocked."""

    install_controlled = ControlledScopeE2ETests.install_controlled
    flow = ControlledScopeE2ETests.flow

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(engine, '_maybe_schedule_async_code_review', return_value=None))

    def invoke_result(self, status='ok'):
        env = engine.runtime_bridge.current_control_env()
        response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'],
            'tower_submit_result', dict(status=status, summary='结构化回执',
                verification=dict(command='test block', exit_code=1 if status == 'blocked' else 0)))
        self.assertTrue(response['ok'], response)

    def test_mcp_blocked_stays_blocked_in_dag_and_chunk_parent(self):
        for dag in (False, True):
            with self.subTest(dag=dag):
                self.install_controlled()
                self.install_config(dict(self.cfg, auto_steward_handoff=True))
                issued, calls, outcomes = False, [], []
                def worker(role, prompt, instruction):
                    nonlocal issued
                    calls.append(role['id'])
                    if role['id'] == 'lead':
                        if issued: return '核对阻塞。<tower-no-proposal/>', None
                        issued = True
                        tasks = [dict(id='build', target_role='builder', task_kind='code',
                            side_effect_class='local_isolated_write', brief='实现', scope_paths=['src/a.py'])]
                        if dag:
                            tasks.append(dict(id='check', target_role='sensor', task_kind='ops',
                                side_effect_class='read_only_idempotent', brief='检查', depends_on=['build']))
                        env = engine.runtime_bridge.current_control_env()
                        reply = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'],
                            'tower_dispatch_tasks', dict(tasks=tasks))
                        self.assertTrue(reply['ok'], reply)
                        return '已派单', None
                    self.invoke_result('blocked')
                    return '依赖阻塞', None
                original = engine.runtime_bridge.execute_structured_dag
                def execute(*args, **kwargs):
                    result = original(*args, **kwargs)
                    outcomes.append(result)
                    return result
                with patch.object(engine.runtime_bridge, 'execute_structured_dag', side_effect=execute):
                    self.flow(worker, 'blocked-' + str(dag))
                self.assertEqual(calls.count('builder'), 1, calls)
                self.assertNotIn('sensor', calls)
                with closing(engine.runtime_bridge._store()) as store:
                    run = engine.runtime_bridge._latest_run(store, self.sid)
                    nodes = store.list_nodes(run.run_id)
                    builders = [n for n in nodes if n.role_id == 'builder']
                    self.assertTrue(builders)
                    for node in builders:
                        self.assertEqual(node.status.value, 'blocked', node.to_dict())
                        self.assertEqual(node.receipt.status.value, 'blocked')
                    if dag:
                        self.assertTrue(outcomes[-1]['blocked_node_ids'], outcomes)
                        self.assertEqual(outcomes[-1]['failed_node_ids'], [])
                        downstream = next(n for n in nodes if n.role_id == 'sensor')
                        self.assertEqual(downstream.status.value, 'canceled')
                        self.assertTrue(downstream.error.startswith('upstream_blocked:'), downstream.to_dict())
                entries = teams.list_ledger_entries(self.sid)
                builder_entries = [e for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'builder']
                self.assertEqual(builder_entries[-1]['meta']['step_status'], 'blocked')
                self.assertEqual(builder_entries[-1]['meta']['repair_round'], 0)
                self.assertFalse(any(e['meta'].get('kind') == 'chunk_self_repair_attempt' for e in entries))
                self.assertFalse(any(e['meta'].get('auto_steward_handoff') for e in entries))
                if dag:
                    summary = next(e['meta'] for e in entries if e['meta'].get('kind') == 'dag_execution_summary')
                    self.assertEqual(summary['blocked_count'], 1)

    def test_mcp_external_authorization_and_true_boundary_writeback(self):
        for variant in ('external_file', 'external_directory', 'workspace_violation', 'external_violation'):
            with self.subTest(variant=variant):
                self.install_controlled()
                external = self.workspace.parent / 'external'
                external.mkdir(exist_ok=True)
                target = (self.workspace / 'forbidden.py' if variant == 'workspace_violation' else
                          external / ('child.py' if variant == 'external_directory' else 'file.py'))
                scopes = ([str(external)] if variant == 'external_directory' else
                          [str(target)] if variant == 'external_file' else ['src/a.py'])
                issued, snapshots, edited, outcomes = False, [], [], []
                def worker(role, prompt, instruction):
                    nonlocal issued
                    if role['id'] == 'lead':
                        if issued: return '核对完成。<tower-no-proposal/>', None
                        issued = True
                        env = engine.runtime_bridge.current_control_env()
                        response = engine.runtime_bridge.invoke_control(env['TOWER_TEAM_STEP_TOKEN'],
                            'tower_dispatch_tasks', dict(tasks=[dict(id='build', target_role='builder',
                                task_kind='code', side_effect_class='local_isolated_write', brief='实现', scope_paths=scopes),
                                dict(id='check', target_role='sensor', task_kind='ops',
                                     side_effect_class='read_only_idempotent', brief='核验', depends_on=['build'])]))
                        self.assertTrue(response['ok'], response)
                        return '已派单', None
                    if role['id'] == 'builder':
                        target.write_text('value = 1\n')
                        edited.append(str(target))
                    self.invoke_result()
                    return '完成', None
                original = engine._execute_role_step
                def step(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[3]['id'] == 'builder': snapshots.append(result)
                    return result
                original_dag = engine.runtime_bridge.execute_structured_dag
                def dag(*args, **kwargs):
                    result = original_dag(*args, **kwargs)
                    outcomes.append(result)
                    return result
                with patch.object(engine.team_policy, 'is_ephemeral_temp_path', return_value=False), \
                        patch.object(runtime, '_is_ephemeral_boundary_path', return_value=False), \
                        patch.object(engine, 'inspect_step_tool_trajectory', side_effect=lambda *a, **k:
                            dict(edited_paths=edited if variant == 'workspace_violation' else [],
                                 external_edited_paths=edited if variant != 'workspace_violation' else [])), \
                        patch.object(engine, '_execute_role_step', side_effect=step), \
                        patch.object(engine.runtime_bridge, 'execute_structured_dag', side_effect=dag):
                    self.flow(worker, variant)
                bad = variant.endswith('violation')
                result = snapshots[0]
                self.assertEqual(bool(result['reply_meta'].get('chunk_boundary_violation')), bad, result)
                self.assertEqual(result['reply_meta']['step_status'], 'failed' if bad else 'ok')
                self.assertIn(str(target.resolve()) if variant != 'workspace_violation' else 'forbidden.py',
                              result['reply_meta']['boundary_observed_files'])
                with closing(engine.runtime_bridge._store()) as store:
                    node = store.get_node(result['orchestration_node_id'])
                    self.assertEqual(node.status.value, 'failed' if bad else 'completed')
                    self.assertEqual(node.receipt.status.value, node.status.value)
                    events = store.list_events(node.run_id)
                    self.assertEqual(any(e.event_kind == 'node_boundary_violation' and e.node_id == node.node_id for e in events), bad)
                entry = next(e for e in teams.list_ledger_entries(self.sid) if e['entry_kind'] == 'role_reply' and e['role_id'] == 'builder')
                self.assertEqual(bool(entry['meta'].get('chunk_boundary_violation')), bad)
                if not bad:
                    self.assertEqual(outcomes[-1]['failed_node_ids'], [])
                    self.assertEqual(outcomes[-1]['canceled_node_ids'], [])
                    self.assertTrue(engine._path_covered_by_scopes(str(target), scopes))

    def test_steward_external_boundary_preserves_revocation_reason(self):
        for authorized in (True, False):
            with self.subTest(authorized=authorized):
                self.install_controlled()
                external = self.workspace.parent / 'steward_external'
                external.mkdir(exist_ok=True)
                target = external / 'file.py'
                scopes = [str(target)] if authorized else [str(external / 'allowed.py')]
                teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder',
                    granted_by='lead', handoff_id='external-test', file_boundaries=scopes, rework_failures=0),
                    sticky_role_id='builder', sticky_role_source='steward_handoff')
                snapshots, calls, edited = [], [], []
                def worker(role, prompt, instruction):
                    calls.append(role['id'])
                    if role['id'] == 'builder':
                        target.write_text('value = 1\n')
                        edited.append(str(target))
                        self.invoke_result()
                    return '完成。<tower-no-proposal/>', None
                original = engine._execute_role_step
                def step(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[3]['id'] == 'builder': snapshots.append(result)
                    return result
                with patch.object(engine.team_policy, 'is_ephemeral_temp_path', return_value=False), \
                        patch.object(runtime, '_is_ephemeral_boundary_path', return_value=False), \
                        patch.object(engine, 'inspect_step_tool_trajectory', side_effect=lambda *a, **k:
                            dict(edited_paths=[], external_edited_paths=edited)), \
                        patch.object(engine, '_execute_role_step', side_effect=step):
                    self.run_inline(worker, prompt='继续后台验收', record_user_entry=False)
                result = snapshots[0]
                self.assertEqual(result['reply_meta']['step_status'], 'ok' if authorized else 'failed')
                with closing(engine.runtime_bridge._store()) as store:
                    node = store.get_node(result['orchestration_node_id'])
                    self.assertEqual(node.status.value, 'completed' if authorized else 'failed')
                    self.assertEqual(node.receipt.status.value, node.status.value)
                revokes = [e for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'steward_re_escalation']
                if authorized:
                    self.assertFalse(revokes, revokes)
                else:
                    self.assertEqual(calls[:2], ['builder', 'lead'])
                    self.assertEqual(revokes[-1]['meta']['reason'], '越界生产文件')

    def test_post_verify_blocked_receipt_reused_without_passing(self):
        self.install_controlled()
        payload = dict(batch_state='settled', handoff_role_id='lead', post_verify_auto_close=True,
            post_verify=[dict(id='a', to='sensor', mode='ops', brief='先验'),
                         dict(id='b', to='sensor', mode='ops', brief='后验', depends_on=['a'])])
        calls = []
        def worker(role, prompt, instruction):
            calls.append(instruction)
            self.invoke_result('blocked')
            return '等待依赖', None
        def run():
            return engine._run_post_deploy_verify_chain(self.board, self.sid, self.cfg,
                teams.active_roles(self.cfg), '部署回执', payload, request_id='blocked-post',
                turn_start_seq=0, stop_event=threading.Event(), worker_executor=worker)
        self.assertFalse(run()[0])
        nid = self.sid + ':post-verify:blocked-post:a'
        with closing(engine.runtime_bridge._store()) as store:
            before = store.get_node(nid).to_dict()
            self.assertEqual(before['status'], 'blocked')
            self.assertEqual(before['receipt']['status'], 'blocked')
        self.assertFalse(run()[0])
        self.assertEqual(calls, ['先验'])
        with closing(engine.runtime_bridge._store()) as store:
            self.assertEqual(store.get_node(nid).to_dict(), before)
        summary = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'post_deploy_verify_chain'][-1]
        self.assertEqual(summary['passed_nodes'], 0)


if __name__ == '__main__':
    unittest.main()
