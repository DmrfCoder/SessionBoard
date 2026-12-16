from contextlib import ExitStack
import sys
import tempfile
from pathlib import Path
from threading import Barrier, Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import team_orchestrator as orchestrator, teams


class ResearchRoutingTests(unittest.TestCase):
    def setUp(self):
        self.role = dict(id='1-2', host='codex', harness='cli', model='gpt-6.2-sol', effort='medium',
                         permission_mode='write', archive_mode='auto', session_policy='reuse')

    def test_role_route_preserves_host_options_including_default(self):
        for team_cfg in (None, {'research_route': {'mode': 'role', 'host': 'antigravity'}}):
            with self.subTest(team_cfg=team_cfg):
                role = orchestrator._apply_level_and_mode_routing(
                    self.role, team_cfg=team_cfg, action_mode='research', level_override='3-1',
                )
                role, codex_options = orchestrator._prepare_dynamic_step_role(Mock(), role, 'max', None)
                for key in ('host', 'harness', 'model', 'effort'):
                    self.assertEqual(role[key], self.role[key])
                self.assertEqual(codex_options, ('gpt-6.2-sol', 'medium'))
                self.assertEqual((role['permission_mode'], role['archive_mode'], role['session_policy']),
                                 ('read_only', 'read_only', 'fresh'))
                self.assertEqual(role['phase_label'], '只读调研')
                self.assertEqual(role['worker_binding_role_id'], '1-2#research')
                self.assertNotIn('research_route_applied', role)
                self.assertEqual(self.role['permission_mode'], 'write')

    def test_custom_routes_isolate_changed_hosts_or_models_and_writable_roles(self):
        for host, harness, model, effort, permission, binding in (
            ('antigravity', 'app', 'gemini-4-neon-high', 'high', 'read_only', '1-2#research'),
            ('codex', 'cli', 'gpt-custom', '', 'read_only', '1-2#research'),
            ('codex', 'auto', 'gpt-6.2-sol', 'low', 'write', '1-2#research'),
            ('codex', 'auto', 'gpt-6.2-sol', 'low', 'read_only', None),
        ):
            with self.subTest(host=host, model=model, permission=permission):
                route = dict(mode='custom', host=host, harness=harness, model=model, effort=effort)
                role_spec = dict(self.role, permission_mode=permission)
                item = (role_spec, '只读取证', False, 'max', False, None, {}, {'action_mode': 'research'})
                role = orchestrator._route_dynamic_delegation(item, '3-1', '2-2', team_cfg={'research_route': route})
                role, _ = orchestrator._prepare_dynamic_step_role(Mock(), role, 'max', None)
                self.assertEqual((role['host'], role['harness'], role['model'], role['effort']),
                                 (host, harness, model, effort or 'medium'))
                self.assertEqual(role.get('worker_binding_role_id'), binding)
                self.assertEqual(role['research_route_applied'], route)
                self.assertIsNot(role['research_route_applied'], route)

    def test_normalizer_prefers_shared_schema_and_supports_mixed_versions(self):
        raw = {'mode': 'custom', 'host': 'codex', 'harness': 'cli', 'model': ' custom ', 'effort': 'xhigh'}
        expected = dict(raw, model='custom')
        with patch.object(teams, 'normalize_research_route', return_value=expected, create=True) as normalize:
            self.assertEqual(orchestrator._normalize_research_route(raw), expected)
            normalize.assert_called_once_with(raw)
        with patch.object(teams, 'normalize_research_route', None, create=True):
            self.assertEqual(orchestrator._normalize_research_route(raw), expected)
            self.assertEqual(orchestrator._normalize_research_route(None)['mode'], 'role')


class ResearchExecutionTests(unittest.TestCase):
    sid = 'acaf0001-0000-4000-8000-000000000001'

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.object(paths, 'DATA_DIR', Path(tmp)))
        stack.enter_context(patch.object(orchestrator, '_should_call_archive_bridge', return_value=False))
        stack.enter_context(patch.object(orchestrator, 'schedule_hide_background_conversation'))
        self.claude = stack.enter_context(patch.object(orchestrator, '_launch_or_resume_claude_worker'))
        teams._invalidate_cache()
        self.addCleanup(teams._invalidate_cache)
        self.cfg = teams.daily_dev_preset()
        self.cfg['final_gate']['enabled'] = False
        self.board = SimpleNamespace(
            lock=RLock(), followups={}, bump_event_seq=Mock(),
            available_models=Mock(return_value=[]),
            sessions={self.sid: {'provider': 'antigravity', 'cwd': tmp}},
        )
        teams.enable_team_session(self.sid, self.cfg)
        self.roles = {role['id']: role for role in self.cfg['roles']}

    def tearDown(self):
        self.claude.assert_not_called()

    def _run_flow(self, executor):
        return orchestrator._run_dynamic_flow(
            self.board, self.sid, self.cfg, self.roles['lead'], '检查配置',
            worker_executor=executor, stop_event=Event(),
        )

    def _run_step(self, role, **options):
        return orchestrator._execute_role_step(
            self.board, self.sid, self.cfg, role, '检查配置', stop_event=Event(), **options,
        )

    def test_serial_research_handoff_and_slot_show_codex_failover(self):
        route = dict(mode='custom', host='antigravity', harness='app', model='gemini-4-neon-high', effort='high')
        self.cfg['research_route'] = route
        calls = []

        def executor(role, _prompt, instruction):
            calls.append(role['host'])
            if role['id'] == 'lead':
                if '执行反馈' not in instruction:
                    return '<tower-delegate to="coder" mode="research">只读核对</tower-delegate>', self.sid
                self.assertIn('Codex CLI 容灾', instruction)
                return '已核对证据', self.sid
            if role['host'] == 'antigravity':
                raise orchestrator._HarnessUnavailablePause(role=role, host='antigravity', reason='桥接离线')
            self.assertEqual((role['model'], role['harness'], role['effort']), ('', 'cli', 'medium'))
            self.assertEqual((role['permission_mode'], role['archive_mode'], role['session_policy']),
                             ('read_only', 'read_only', 'fresh'))
            state = teams.get_team_session(self.sid)['state']
            slot, = state['active_roles']
            self.assertEqual((slot['host'], slot['permission_mode'], slot['action_mode']),
                             ('codex', 'read_only', 'research'))
            self.assertIn('Codex 容灾', slot['phase_label'])
            return '已提取证据', 'w-codex'

        with patch.object(orchestrator, '_is_codex_cli_available', return_value=True):
            self.assertEqual(self._run_flow(executor), 'completed')
        self.assertEqual(calls, ['antigravity', 'antigravity', 'codex', 'antigravity'])
        entries = teams.list_ledger_entries(self.sid)
        handoff, = [e['meta'] for e in entries
                    if e['entry_kind'] == 'handoff' and e['meta'].get('action_mode') == 'research']
        self.assertEqual(handoff['research_route_applied'], route)
        notice, = [e['meta'] for e in entries if e['meta'].get('event') == 'readonly_host_failover']
        reply, = [e['meta'] for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] == 'coder']
        self.assertEqual(reply['failover'], {'from_host': 'antigravity', 'to_host': 'codex', 'reason': '桥接离线'})
        self.assertEqual(notice['failover'], reply['failover'])
        state = teams.get_team_session(self.sid)
        self.assertEqual(state['state']['hop_count'], 1)
        self.assertEqual(state['workers']['coder#research#codex-fallback']['worker_session_id'], 'w-codex')

    def test_parallel_review_slices_retry_once_with_distinct_bindings(self):
        overlap = Barrier(2, timeout=3)

        def executor(role, _prompt, instruction):
            if role['id'] == 'lead':
                if '执行反馈' in instruction:
                    self.assertLess(instruction.index('切片甲的证据'), instruction.index('切片乙的证据'))
                    return '审查完成', self.sid
                return (
                    '<tower-delegate to="reviewer" mode="review" slice="甲">切片甲</tower-delegate>'
                    '<tower-delegate to="reviewer" mode="review" slice="乙">切片乙</tower-delegate>', self.sid,
                )
            if role['host'] == 'antigravity':
                raise RuntimeError('Antigravity CLI 子会话启动超时' if instruction == '切片甲' else 'HTTP 429: quota exceeded')
            overlap.wait()
            self.assertEqual((role['host'], role['effort'], role['model']), ('codex', 'high', ''))
            return f'{instruction}的证据<tower-verdict status="PASS"/>', f'w-{instruction}'

        with patch.object(orchestrator, '_is_codex_cli_available', return_value=True):
            self.assertEqual(self._run_flow(executor), 'completed')
        info = teams.get_team_session(self.sid)
        bindings = [w for key, w in info['workers'].items() if key.startswith('reviewer#review#codex-fallback#')]
        self.assertEqual({w['worker_session_id'] for w in bindings}, {'w-切片甲', 'w-切片乙'})
        self.assertEqual(info['state']['active_roles'], [])
        self.assertEqual(info['state']['hop_count'], 1)
        replies = [e['meta'] for e in teams.list_ledger_entries(self.sid)
                   if e['entry_kind'] == 'role_reply' and e['role_id'] == 'reviewer']
        self.assertEqual([(r['slice_label'], r['verdict'], r['failover']['to_host']) for r in replies],
                         [('甲', 'PASS', 'codex'), ('乙', 'PASS', 'codex')])

    def test_no_codex_cli_preserves_existing_pause(self):
        def executor(role, _prompt, _instruction):
            if role['id'] == 'lead':
                return '<tower-delegate to="reviewer" mode="review">核查</tower-delegate>', self.sid
            raise orchestrator._HarnessUnavailablePause(role=role, host='antigravity', reason='桌面桥接未连接')

        with patch.object(orchestrator, 'resolve_codex_cli', side_effect=orchestrator.BridgeError('找不到 Codex CLI')):
            self.assertEqual(self._run_flow(executor), 'paused_checkpoint')
        checkpoint = teams.get_team_session(self.sid)['state']['checkpoint']
        self.assertEqual((checkpoint['kind'], checkpoint['blocked_host'], checkpoint['blocked_role_id']),
                         ('harness_unavailable', 'antigravity', 'reviewer'))

    def test_write_coordinator_and_unrelated_failures_preserve_original_error(self):
        review = orchestrator._apply_level_and_mode_routing(self.roles['reviewer'], action_mode='review')
        for role, coordinator, error in (
            (dict(self.roles['coder'], host='antigravity'), False, 'pause'),
            (dict(self.roles['lead'], permission_mode='read_only'), True, 'pause'),
            (review, False, '工作目录不可访问'),
            (review, False, 'Antigravity 已领取创建会话请求但回执超时，请先核对桌面端是否已启动该任务。'),
        ):
            with self.subTest(role=role['id'], error=error):
                exc = (orchestrator._HarnessUnavailablePause(role=role, host='antigravity', reason='桥接离线')
                       if error == 'pause' else RuntimeError(error))
                executor = Mock(side_effect=exc)
                with patch.object(orchestrator, '_is_codex_cli_available', return_value=True) as probe:
                    with self.assertRaises(type(exc)) as caught:
                        self._run_step(role, dynamic_controller=coordinator, worker_executor=executor)
                self.assertIs(caught.exception, exc)
                executor.assert_called_once()
                probe.assert_not_called()

    def test_codex_fallback_error_does_not_trigger_another_retry(self):
        role = orchestrator._apply_level_and_mode_routing(self.roles['reviewer'], action_mode='plan')
        executor = Mock(side_effect=[RuntimeError('bridge unavailable'), RuntimeError('rate-limit')])
        with patch.object(orchestrator, '_is_codex_cli_available', return_value=True) as probe:
            with self.assertRaisesRegex(RuntimeError, '^rate-limit$'):
                self._run_step(role, worker_executor=executor)
        self.assertEqual([call.args[0]['host'] for call in executor.call_args_list], ['antigravity', 'codex'])
        probe.assert_called_once()

    def test_recovery_harvests_completed_codex_fallback_without_redispatch(self):
        role = orchestrator._apply_level_and_mode_routing(self.roles['reviewer'], action_mode='review')
        attach = {
            'host': 'codex', 'harness': 'cli', 'worker_sid': 'w-codex',
            'worker_binding_role_id': 'reviewer#review#codex-fallback',
            'failover': {'from_host': 'antigravity', 'to_host': 'codex', 'reason': '桥接离线'},
        }
        executor = Mock()
        with patch.object(orchestrator, '_extract_latest_assistant_reply', return_value='结论<tower-verdict status="PASS"/>'):
            result = self._run_step(role, resume_attach=attach, worker_executor=executor, expect_verdict=True)
        executor.assert_not_called()
        self.assertEqual(result['verdict'], 'PASS')
        self.assertEqual(result['reply_meta']['failover'], attach['failover'])
        self.assertEqual(result['worker_binding_role_id'], attach['worker_binding_role_id'])

    def test_antigravity_resume_bridge_error_launches_fresh_readonly_codex(self):
        role = dict(self.roles['reviewer'], action_mode='plan', session_policy='reuse')
        teams.bind_worker_session(self.sid, role['id'], 'w-existing', 'antigravity', 'w-existing')

        def await_reply(_board, _root_sid, worker_sid, *_args, **_options):
            if worker_sid == 'w-existing':
                raise RuntimeError('bridge unavailable')
            tail = {'messages': [{'role': 'assistant', 'text': '正在核对'}]}
            with patch.object(orchestrator, 'read_raw_host_transcript', return_value=tail), \
                 patch.object(orchestrator.followup_outbox, 'reconcile'):
                messages = orchestrator.read_team_transcript(self.board, self.sid)['messages']
            live, = [m['team_meta'] for m in messages if m.get('team_meta', {}).get('kind') == 'role_live']
            self.assertEqual((live['host'], live['actual_harness'], live['model']), ('codex', 'cli', ''))
            self.assertEqual(live['failover']['reason'], 'bridge unavailable')
            return '已检查'

        with patch.object(orchestrator, '_launch_or_resume_antigravity_worker', return_value=('w-existing', 2, 'app')) as agy, \
             patch.object(orchestrator, '_await_worker_reply', side_effect=await_reply), \
             patch.object(orchestrator, '_is_codex_cli_available', return_value=True), \
             patch.object(orchestrator, '_launch_or_resume_codex_worker', return_value=('w-new', 0, 'cli')) as codex:
            result = self._run_step(role)
        self.assertEqual(agy.call_args.args[-1]['worker_session_id'], 'w-existing')
        self.assertIsNone(codex.call_args.args[-1])
        self.assertEqual(codex.call_args.args[2]['permission_mode'], 'read_only')
        self.assertEqual(codex.call_args.kwargs['codex_options'], (None, 'high'))
        self.assertEqual(codex.call_args.kwargs['binding_role_id'], 'reviewer#plan#codex-fallback')
        self.assertEqual(result['worker_sid'], 'w-new')

    def test_reused_worker_permission_is_visible_before_resume_dispatch(self):
        role = dict(self.roles['reviewer'], action_mode='plan', session_policy='reuse')
        teams.bind_worker_session(self.sid, role['id'], 'w-existing', 'antigravity', 'w-existing')

        def executor(_role, _prompt, _brief):
            state = teams.get_team_session(self.sid)['state']
            slot, = state['active_roles']
            self.assertEqual((slot['worker_sid'], slot['permission_mode'], slot['action_mode']),
                             ('w-existing', 'read_only', 'plan'))
            return '已检查', 'w-existing'

        self._run_step(role, worker_executor=executor)
        bare_slot = orchestrator._make_active_role_slot(dict(role, permission_mode='', action_mode=''))
        self.assertEqual(bare_slot['permission_mode'], 'write')
        self.assertNotIn('action_mode', bare_slot)

    def test_live_transcript_prefers_worker_sid_and_falls_back_to_cold_role_slot(self):
        reviewer = self.roles['reviewer']
        cold_slot = orchestrator._make_active_role_slot(
            dict(reviewer, action_mode='plan'), phase_label='只读策划',
        )
        exact_slot = orchestrator._make_active_role_slot(
            dict(reviewer, action_mode='review'), worker_sid='w-live', phase_label='独立审查',
        )
        other_slot = orchestrator._make_active_role_slot(dict(self.roles['coder'], action_mode='code'))

        for slots, expected in (([cold_slot, exact_slot], exact_slot), ([other_slot, cold_slot], cold_slot)):
            with self.subTest(action=expected['action_mode']):
                teams.update_team_state(
                    self.sid, status='running', active_worker_sid='w-live', active_role_id=reviewer['id'],
                    active_roles=slots,
                )
                with patch.object(orchestrator, 'read_raw_host_transcript', return_value={
                    'messages': [{'role': 'assistant', 'text': '正在核查'}],
                }):
                    messages = orchestrator.read_team_transcript(self.board, self.sid)['messages']
                live, = [msg['team_meta'] for msg in messages if msg.get('team_meta', {}).get('kind') == 'role_live']
                self.assertEqual(live.get('action_mode'), expected['action_mode'])
                self.assertEqual(live.get('phase_label'), expected['phase_label'])

    def test_antigravity_app_launch_and_resume_publish_permission_before_dispatch(self):
        cwd = self.board.sessions[self.sid]['cwd']
        role = orchestrator._apply_level_and_mode_routing(self.roles['reviewer'], action_mode='review')

        def launch(job, *, timeout):
            entry = orchestrator.antigravity_launches(self.board)[job['launch_id']]
            self.assertEqual((entry['team_permission_mode'], entry['team_action_mode']), ('read_only', 'review'))
            entry['session_id'] = 'w-app'
            self.board.sessions['w-app'] = {'native_session_id': 'native-app', 'provider': 'antigravity'}
            return {'ok': True}

        def resume(_board, worker_sid, _spec):
            entry, = orchestrator.antigravity_launches(self.board).values()
            self.assertEqual(worker_sid, 'w-app')
            self.assertEqual((entry['team_permission_mode'], entry['team_action_mode']), ('write', 'code'))

        with patch.object(orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {'direct': True})), \
             patch.object(orchestrator, 'run_direct_agentapi_job', side_effect=launch), \
             patch.object(orchestrator, 'dispatch_antigravity_sidecar_followup', side_effect=resume) as send, \
             patch.object(orchestrator, 'read_raw_host_transcript', return_value={'messages': []}):
            self.assertEqual(orchestrator._launch_or_resume_antigravity_worker(
                self.board, self.sid, role, cwd, 'prompt', 'brief', None, None, harness_override='app',
            ), ('w-app', 0, 'app'))
            self.assertEqual(orchestrator._launch_or_resume_antigravity_worker(
                self.board, self.sid, dict(role, permission_mode='write', action_mode='code'),
                cwd, 'prompt', 'brief', None, {'worker_session_id': 'w-app'}, harness_override='app',
            ), ('w-app', 0, 'app'))
            send.assert_called_once()



class TeamClaudeWorkerToolTests(unittest.TestCase):
    def test_new_team_worker_cannot_use_claude_native_subagents(self):
        captured = {}

        def fake_build(cwd, prompt, **kw):
            captured.update(kw)
            raise RuntimeError('stop after build')

        board = SimpleNamespace(lock=RLock(), sessions={}, followups={})
        role = {'id': '2-2', 'name': '方向技术骨干', 'mention': '2-2', 'host': 'claude', 'model': 'fable',
                'effort': 'medium', 'permission_mode': 'write'}
        with tempfile.TemporaryDirectory() as data, ExitStack() as stack:
            stack.enter_context(patch.object(paths, 'DATA_DIR', Path(data)))
            stack.enter_context(patch.object(orchestrator.claude_launch, 'is_trusted', return_value=True))
            stack.enter_context(patch.object(orchestrator.session_hosts, 'register', return_value='w-sid'))
            stack.enter_context(patch.object(teams, 'bind_worker_session'))
            stack.enter_context(patch.object(orchestrator.cli_turn_runner, 'build_claude_command', side_effect=fake_build))
            with self.assertRaisesRegex(RuntimeError, 'stop after build'):
                orchestrator._launch_or_resume_claude_worker(board, 'root-sid', role, data, '任务', '任务', [], None)
        self.assertIs(captured.get('deny_subagents'), True)


if __name__ == '__main__':
    unittest.main()
