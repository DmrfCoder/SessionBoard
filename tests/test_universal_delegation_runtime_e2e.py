"""Isolated end-to-end checks for generic control transfers and evidence chains."""
from copy import deepcopy
import json
from pathlib import Path
import sys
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
        self.assertEqual(runtime.extract_spec_contract('{"file_boundaries":"src"}')['file_boundaries'], [])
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


class RuntimeE2ETests(TeamTurnSandbox, unittest.TestCase):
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
            teams.update_team_state(self.sid, sticky_role_id=senior, sticky_role_source='auto_escalation')
            spec = '<tower-spec>\n## 文件边界\n- src/allowed.py\n## 验收命令\n- python -m unittest\n</tower-spec>'
            def execute(role, prompt, *args, **kwargs):
                if role['id'] == senior:
                    return (spec + '\n<tower-delegate to="auto" handoff="steward">在边界内推进与收口</tower-delegate>', None)
                self.assertTrue(self.state()['execution_steward']['active'])
                self.assertIn('锁定契约', prompt)
                return ('已按契约完成并全绿。', None)
            worker = Mock(side_effect=execute)
            self.run_inline(worker, prompt='按已定方案开工', user_meta={}, request_id='handoff-' + cfg['id'],
                system_trigger={'kind': 'gate_rework'}, record_user_entry=False)
            # Explicitly preserve senior default for this internal turn.
            called = [c.args[0]['id'] for c in worker.call_args_list]
            self.assertIn(steward['id'], called)
            self.assertIsNone(self.state().get('execution_steward'))

    def test_lifecycle_preserves_async_and_deploy_but_releases_completed(self):
        state = dict(sticky_role_id='builder', sticky_role_source='steward_handoff', execution_steward={'active': True})
        self.assertEqual(engine._release_completed_sticky_role(self.cfg, state, outcome='awaiting_async'), {})
        self.assertEqual(engine._release_completed_sticky_role(self.cfg, state, outcome='completed', waiting_for_deploy=True), {})
        self.assertIsNone(engine._release_completed_sticky_role(self.cfg, state, outcome='completed')['execution_steward'])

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
        for variant in ('explicit', 'boundary', 'rework', 'deploy', 'legacy_deploy'):
            cfg = self.flat_runtime_config()
            self.install_config(cfg)
            teams.update_team_state(self.sid, execution_steward=dict(active=True, role_id='builder', granted_by='lead',
                handoff_id='local-grant', spec_text='locked', file_boundaries=['src/allowed.py'], verify_commands=[],
                rework_failures=2 if variant == 'rework' else 0), sticky_role_id='builder', sticky_role_source='steward_handoff')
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
            self.run_inline(worker, **options)
            self.assertEqual([c.args[0]['id'] for c in worker.call_args_list][-1], 'lead')
            self.assertIsNone(self.state().get('execution_steward'))
            if (self.workspace / 'outside.py').exists(): (self.workspace / 'outside.py').unlink()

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

    def test_closeout_failure_is_not_recorded_as_auto_closed(self):
        self.install_config(self.flat_runtime_config())
        def execute(role, prompt, *args, **kwargs):
            if role['id'] == 'builder': raise RuntimeError('closeout failure original evidence')
            return ('验收回执已核对。<tower-no-proposal/>', None)
        worker = Mock(side_effect=execute)
        self.run_inline(worker, prompt='部署回执', record_user_entry=False, request_id='closeout-failure',
            user_meta=dict(internal_worktree_task='post_deploy_continue', batch_state='settled', handoff_role_id='lead',
                post_verify_auto_close=True, post_verify=[dict(id='v', to='sensor', mode='ops', brief='核验')]))
        self.assertEqual([c.args[0]['id'] for c in worker.call_args_list], ['sensor', 'builder', 'lead'])
        stats = [e['meta'] for e in teams.list_ledger_entries(self.sid) if e['meta'].get('kind') == 'post_deploy_verify_chain'][-1]
        self.assertTrue(stats['all_green'])
        self.assertFalse(stats['auto_closed'])
        self.assertEqual(stats['escalated_reason'], 'closeout_failed')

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
