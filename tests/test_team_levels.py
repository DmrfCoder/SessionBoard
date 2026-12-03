"""Focused regressions for the role ladder and its delegation protocol."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import team_orchestrator as orchestrator, teams


class TeamLevelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name) / 'data'
        self.data.mkdir()
        data_dir_patch = patch.object(paths, 'DATA_DIR', self.data)
        data_dir_patch.start()
        self.addCleanup(data_dir_patch.stop)
        self.addCleanup(teams._invalidate_cache)
        self.cfg = teams.validate_team_config(teams.tiered_dev_preset())
        self.roles = {role['id']: role for role in self.cfg['roles']}
        self.sid = '45a1bc34-2571-4428-b99a-5cc553bf2472'

    def test_role_level_normalization_and_session_projection(self):
        for value, expected in ((' L1-2 ', '1-2'), ('l2-1', '2-1'), ('2-2', '2-2'), ('3-1', '3-1'),
                                ('3-1-2', ''), ('LL1-2', ''), ('', ''), (None, ''), (12, '')):
            with self.subTest(value=value):
                self.assertEqual(teams.validate_role_spec({'id': 'custom', 'level': value})['level'], expected)
        teams.enable_team_session(self.sid, self.cfg)
        roles = teams.public_session_info(self.sid)['roles']
        self.assertEqual({role['id']: role['level'] for role in roles},
                         {'3-1': '3-1', '2-2': '2-2', '2-1': '2-1', '1-2': '1-2', 'operator': '1-2', 'qa': '1-2'})

    def test_tiered_preset(self):
        preset = teams.tiered_dev_preset()
        self.assertEqual((preset['id'], preset['name'], preset['mode'], preset['coordinator_role']),
                         ('tiered-dev', '研发职级梯队', 'dynamic', '3-1'))
        self.assertEqual((preset['max_hops'], preset['max_revisions'], preset['max_role_cycles']), (20, 2, 6))
        self.assertEqual(preset['final_gate'], teams.DEFAULT_FINAL_GATE)
        self.assertIsNot(preset['final_gate'], teams.DEFAULT_FINAL_GATE)
        expected = {
            '3-1': ('antigravity', 'auto', 'gemini-4-neon-xhigh', 'xhigh', 'write', '#1e3a8a'),
            '2-2': ('antigravity', 'auto', 'gemini-4-neon-high', 'high', 'read_only', '#7c3aed'),
            '2-1': ('codex', 'cli', 'gpt-6.2-sol', 'high', 'write', '#0f766e'),
            '1-2': ('codex', 'cli', 'gpt-6.2-sol', 'medium', 'write', '#0284c7'),
            'operator': ('codex', 'app', 'gpt-6.1-terra', 'medium', 'standard', '#059669'),
            'qa': ('codex', 'cli', 'gpt-6.2-sol', 'medium', 'standard', '#16a34a'),
        }
        fields = ('host', 'harness', 'model', 'effort', 'permission_mode', 'color')
        self.assertEqual({key: tuple(role[field] for field in fields) for key, role in self.roles.items()}, expected)
        self.assertEqual([role['id'] for role in self.roles.values() if role['can_delegate']], ['3-1'])
        self.assertEqual(self.roles['2-2']['session_policy'], 'fresh')
        self.assertFalse(self.roles['2-2']['review_gate'])
        self.assertEqual(self.roles['2-2']['archive_mode'], 'read_only')
        self.assertEqual(self.roles['qa']['archive_mode'], 'skip_context')
        self.assertTrue(self.roles['qa']['optional'])

    def test_tiered_migration_preserves_existing_and_custom_presets(self):
        catalog = teams.load_catalog()
        self.assertIn('tiered-dev', {preset['id'] for preset in catalog['presets']})
        daily = dict(teams.daily_dev_preset(), name='用户自定义日常开发')
        custom = dict(daily, id='custom')
        saved = teams.save_catalog({'presets': [daily, custom]})
        self.assertEqual([preset['id'] for preset in saved['presets']], ['daily-dev', 'custom'])
        for existing_tier in (False, True):
            with self.subTest(existing_tier=existing_tier):
                conn = teams._open_db(write=True)
                try:
                    with conn:
                        conn.execute("DELETE FROM team_meta WHERE key='seed_tiered_dev_v1'")
                        if existing_tier:
                            tier = dict(self.cfg, name='用户自定义职级梯队')
                            conn.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'",
                                         (json.dumps(tier),))
                finally:
                    conn.close()
                teams.ensure_seeded()
                migrated = teams.load_catalog()['presets']
                self.assertEqual(migrated[:2], saved['presets'])
                self.assertEqual(migrated[2]['id'], 'tiered-dev')
                self.assertEqual(migrated[2]['name'], '用户自定义职级梯队' if existing_tier else self.cfg['name'])
        self.assertIn(self.cfg, teams.reset_seed_catalog()['presets'])

    def test_level_mention_matches_only_full_token(self):
        light = self.roles['1-2']
        patterns = teams._role_match_patterns(self.cfg['roles'])
        self.assertEqual(teams._match_roles_in_text('请 @1-2 处理', patterns), [light])
        self.assertEqual(teams._match_roles_in_text('请看 @3-1-2 或 1-2-extra', patterns), [])
        self.assertEqual(teams.parse_user_mention('@1-2，请调研', self.cfg['roles']), (light, '请调研'))

    def test_v4_adds_routing_without_changing_legacy_tuples(self):
        text = (
            '<tower-delegate to="@1-2" level=" L2-1 " mode=" Research " effort="low" fresh="yes" '
            'verify="none" slice="调研" scope="docs/a.md" parallel="false">读仓</tower-delegate>'
            '<tower-delegate to="2-2" action=" REVIEW " mode="PLAN">规划</tower-delegate>'
            '<tower-delegate to="2-2" action=" REVIEW " level="bad">审查</tower-delegate>'
        )
        v4 = teams.parse_delegations_v4(text, self.cfg['roles'])
        self.assertEqual([item[7] for item in v4], [
            {'level': '2-1', 'action_mode': 'research'},
            {'level': '', 'action_mode': 'plan'},
            {'level': '', 'action_mode': 'review'},
        ])
        for size, parse in ((4, teams.parse_delegations), (5, teams.parse_delegations_extended),
                            (6, teams.parse_delegations_v2), (7, teams.parse_delegations_v3)):
            self.assertEqual(parse(text, self.cfg['roles']), [item[:size] for item in v4])
            self.assertEqual(orchestrator._normalize_delegation_tuple(v4[0][:size], include_routing=True)[7], {})
        self.assertEqual(orchestrator._serialize_delegation_item(v4[0])['routing_meta'], v4[0][7])

    def test_route_modes_and_effort(self):
        route = orchestrator._apply_level_and_mode_routing
        light, dev, reviewer = (self.roles[key] for key in ('1-2', '2-1', '2-2'))
        research = route(light, action_mode='research')
        self.assertEqual(research, dict(light, effective_level='1-2', action_mode='research', host='antigravity',
                                        harness='auto', model='gemini-4-neon-medium', effort='medium',
                                        permission_mode='read_only', archive_mode='read_only', session_policy='fresh',
                                        phase_label='只读调研', worker_binding_role_id='1-2#research'))
        self.assertNotIn('worker_binding_role_id', route(reviewer, action_mode='research'))
        down = route(dev, level_override='1-2', action_mode='code')
        self.assertEqual((down['effort'], down['effective_level'], down['phase_label']), ('medium', '1-2', '轻量修改'))
        self.assertEqual(route(light, level_override='2-1')['effort'], 'high')
        self.assertEqual(route(reviewer, level_override='1-2')['model'], 'gemini-4-neon-medium')
        effort = route(dev, level_override='1-2', effort_override='xhigh')
        self.assertEqual(orchestrator.apply_step_effort_override(effort, 'xhigh')['effort'], 'xhigh')
        self.assertEqual(effort['effort'], 'high')
        self.assertEqual(route(dev, action_mode='plan')['permission_mode'], 'read_only')
        self.assertEqual(route(dev, action_mode='ops')['permission_mode'], 'standard')
        self.assertEqual(route(reviewer, action_mode='code')['permission_mode'], 'read_only')
        review = route(dev, action_mode='review')
        self.assertEqual((review['permission_mode'], review['session_policy'], review['review_gate'], review['phase_label']),
                         ('read_only', 'fresh', True, '代码审查'))

    def test_level_override_resolves_effort_in_both_directions(self):
        route = orchestrator._apply_level_and_mode_routing
        dev = self.roles['2-1']
        self.assertEqual(route(dev, level_override='3-1')['effort'], 'xhigh')
        for level in ('2-1', '2-2'):
            for effort in ('minimal', 'low', 'medium', 'xhigh', 'max'):
                with self.subTest(level=level, effort=effort):
                    self.assertEqual(route(dict(dev, effort=effort), level_override=level)['effort'], 'high')
        for effort in ('high', 'xhigh', 'max'):
            with self.subTest(effort=effort):
                self.assertEqual(route(dict(dev, effort=effort), level_override='1-2')['effort'], 'medium')
        self.assertEqual(route(dict(dev, effort='low'), level_override='1-2')['effort'], 'low')

    def test_level_only_model_override_reaches_reused_antigravity_app_worker(self):
        board, _ = self._flow_fixture()
        worker_sid = 'antigravity-app-worker'
        board.sessions[worker_sid] = {'endpoint': 'antigravity_app'}
        reviewer = dict(self.roles['2-2'], harness='app', session_policy='reuse')
        teams.bind_worker_session(self.sid, reviewer['id'], worker_sid, 'antigravity', worker_sid)
        self.assertIsNone(teams.get_team_session(self.sid)['workers'][reviewer['id']]['app_model'])

        for level, effort in (('3-1', 'xhigh'), ('1-2', 'medium')):
            with self.subTest(level=level), \
                 patch.object(orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {'sidecar': True})), \
                 patch.object(orchestrator, '_launch_or_resume_antigravity_worker', return_value=(worker_sid, 0, 'app')) as launch, \
                 patch.object(orchestrator, '_notify_role_delegation'), \
                 patch.object(orchestrator, '_await_worker_reply', return_value='完成'):
                step_role = orchestrator._apply_level_and_mode_routing(reviewer, level_override=level)
                self.assertEqual(step_role['model'], f'gemini-4-neon-{effort}')
                orchestrator._execute_role_step(board, self.sid, self.cfg, step_role, '核验')
                self.assertEqual(launch.call_args.args[7]['worker_session_id'], worker_sid)
                self.assertTrue(launch.call_args.kwargs['override_app_model'])
                self.assertEqual(launch.call_args.args[2]['model'], f'gemini-4-neon-{effort}')

    def test_prompt_injects_discipline_and_coordinator_protocol(self):
        for level, role_id in (('1-2', 'qa'), ('2-1', '2-1'), ('2-2', '2-2'), ('3-1', '3-1')):
            prompt, _ = teams.build_worker_prompt_with_delta(
                self.sid, self.cfg, self.roles[role_id], '任务',
                allow_delegation=(level == '3-1'), is_coordinator=(level == '3-1'),
            )
            self.assertIn(f'职级纪律（{level}）', prompt)
            self.assertEqual('mode="research|plan|code|ops|review"' in prompt, level == '3-1')
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, self.roles['2-1'], '部署回测', effective_level='1-2', action_mode='ops',
        )
        self.assertIn('职级纪律（1-2）', prompt)
        self.assertIn('严禁修改业务源码', prompt)

    def test_prompt_uses_code_review_fallback_without_repeating_redundant(self):
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, self.roles['3-1'], '修复小问题', allow_delegation=True, is_coordinator=True,
        )
        self.assertIn('与冗余的 代码审查/重型部署环节', prompt)
        self.assertNotIn('与冗余的 冗余代码审查', prompt)

    def _flow_fixture(self):
        repo = self.data.parent / 'repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        self.cfg['final_gate']['enabled'] = False
        teams.enable_team_session(self.sid, self.cfg, virtual_root=True)
        board = Mock(lock=threading.RLock(), sessions={self.sid: {'cwd': str(repo), 'provider': 'antigravity'}})
        return board, repo

    def test_dynamic_research_preserves_execution_binding_and_exposes_metadata(self):
        board, _ = self._flow_fixture()
        teams.bind_worker_session(self.sid, '1-2', 'codex-worker', 'codex', 'codex-worker')
        observed = {}

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                if observed:
                    return '已汇总', None
                return '<tower-delegate to="1-2" mode="research" level="2-1">调研</tower-delegate>', None
            observed.update(teams.public_session_info(self.sid))
            self.assertIn('职级纪律（2-1）', prompt)
            return '调研完成', 'agy-worker'

        outcome = orchestrator._run_dynamic_flow(board, self.sid, self.cfg, self.roles['3-1'], '调研', worker_executor=worker)
        self.assertEqual(outcome, 'completed')
        workers = teams.get_team_session(self.sid)['workers']
        self.assertEqual(workers['1-2']['worker_session_id'], 'codex-worker')
        self.assertEqual(workers['1-2#research']['worker_session_id'], 'agy-worker')
        self.assertEqual(observed['active_role_host'], 'antigravity')
        ledger = teams.list_ledger_entries(self.sid)
        handoff = next(entry for entry in ledger if entry['entry_kind'] == 'handoff')
        reply = next(entry for entry in ledger if entry['entry_kind'] == 'role_reply' and entry['role_id'] == '1-2')
        for meta in (observed['active_roles'][0], handoff['meta'], reply['meta']):
            self.assertEqual({key: meta[key] for key in ('role_level', 'effective_level', 'action_mode', 'phase_label')},
                             {'role_level': '1-2', 'effective_level': '2-1', 'action_mode': 'research', 'phase_label': '只读调研'})
        self.assertEqual(handoff['meta']['to_host'], 'antigravity')

    def test_self_review_blocked_after_actual_write_and_independent_review_allowed(self):
        board, repo = self._flow_fixture()
        replies = iter((
            '<tower-delegate to="2-1" mode="code">实现</tower-delegate>'
            '<tower-delegate to="1-2" mode="code">自检</tower-delegate>'
            '<tower-delegate to="2-2" mode="review">独立审查</tower-delegate>'
            '<tower-delegate to="2-1" mode="review">自审</tower-delegate>'
            '<tower-delegate to="1-2" mode="review">审查已有代码</tower-delegate>',
            '收口',
        ))
        reviewed_by = []

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                if instruction != '实现并审查':
                    self.assertIn('已阻止 @2-1 审查自己在本轮的改动', instruction)
                return next(replies), None
            if role['id'] == '2-1' and role['action_mode'] == 'code':
                (repo / 'app.py').write_text('value = 1\n')
            if role['action_mode'] == 'review':
                reviewed_by.append(role['id'])
                self.assertIn('评审门禁协议', prompt)
                self.assertEqual(role['permission_mode'], 'read_only')
                return '<tower-verdict status="PASS">通过</tower-verdict>', None
            return '执行完成', None

        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '实现并审查', worker_executor=worker,
        ), 'completed')
        self.assertCountEqual(reviewed_by, ['2-2', '1-2'])
        blocked = [entry for entry in teams.list_ledger_entries(self.sid) if entry['meta'].get('self_review_blocked')]
        self.assertEqual([entry['meta']['to_mention'] for entry in blocked], ['2-1'])
        self.assertEqual(blocked[0]['meta']['action_mode'], 'review')

    def _run_parallel_review(self, light_changed_path=None):
        board, repo = self._flow_fixture()
        started = threading.Barrier(2)
        changed = threading.Event()
        calls = []

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                if instruction == '并行处理':
                    return (
                        '<tower-delegate to="2-1" mode="code" scope="a.py">修改</tower-delegate>'
                        '<tower-delegate to="1-2" mode="code" scope="b.py">检查</tower-delegate>'
                        '<tower-delegate to="1-2" mode="review">审查</tower-delegate>'
                        '<tower-delegate to="2-1" mode="review">自审</tower-delegate>', None,
                    )
                return '完成', None
            if role['action_mode'] == 'review':
                calls.append(role['id'])
                return '<tower-verdict status="PASS">通过</tower-verdict>', None
            started.wait(timeout=3)
            if role['id'] == '2-1':
                (repo / 'a.py').write_text('value = 1\n')
                changed.set()
            else:
                self.assertTrue(changed.wait(timeout=3))
                if light_changed_path:
                    (repo / light_changed_path).write_text('value = 2\n')
            return '完成', None

        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '并行处理', worker_executor=worker,
        ), 'completed')
        entries = teams.list_ledger_entries(self.sid)
        attributed = {
            entry['role_id']: entry['meta']['scoped_changed_files']
            for entry in entries if entry['entry_kind'] == 'role_reply' and entry['meta'].get('parallel_batch_id')
        }
        blocked = [entry['meta']['to_mention'] for entry in entries if entry['meta'].get('self_review_blocked')]
        return calls, attributed, blocked

    def test_parallel_review_guard_attributes_changes_to_the_declared_scope(self):
        calls, attributed, blocked = self._run_parallel_review()
        self.assertEqual(calls, ['1-2'])
        self.assertEqual(attributed, {'2-1': ['a.py'], '1-2': []})
        self.assertEqual(blocked, ['2-1'])

    def test_parallel_review_guard_attributes_unclaimed_changes(self):
        calls, attributed, blocked = self._run_parallel_review('out_of_scope.py')
        self.assertEqual(calls, [])
        self.assertEqual(attributed, {'2-1': ['a.py'], '1-2': ['out_of_scope.py']})
        self.assertEqual(blocked, ['1-2', '2-1'])

    def test_ops_writer_cannot_review_in_the_same_delegation_batch(self):
        board, repo = self._flow_fixture()
        reviewed_by = []

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                if instruction == '排障并审查':
                    return (
                        '<tower-delegate to="2-1" mode="ops">排障</tower-delegate>'
                        '<tower-delegate to="2-1" mode="review">自审</tower-delegate>'
                        '<tower-delegate to="2-2" mode="review">独立审查</tower-delegate>', None,
                    )
                self.assertIn('已阻止 @2-1 审查自己在本轮的改动', instruction)
                return '完成', None
            if role['action_mode'] == 'ops':
                self.assertEqual(role['permission_mode'], 'standard')
                (repo / 'a.py').write_text('value = 1\n')
                return '完成排障', None
            reviewed_by.append(role['id'])
            return '<tower-verdict status="PASS">通过</tower-verdict>', None

        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '排障并审查', worker_executor=worker,
        ), 'completed')
        self.assertEqual(reviewed_by, ['2-2'])

    def test_resume_recovers_unclaimed_changes_in_older_parallel_replies(self):
        board, _ = self._flow_fixture()
        turn_start_seq = teams.append_ledger_entry(self.sid, 'user', '并行修改')
        for scope in ('a.py', 'b.py'):
            teams.append_ledger_entry(self.sid, 'handoff', '处理', role_id='3-1',
                                      meta={'parallel_batch_id': 'old-batch', 'scope_paths': [scope]})
        for role_id, scope, changed_files in (
            ('2-1', 'a.py', ['b.py']),
            ('1-2', 'b.py', ['out_of_scope.py']),
        ):
            teams.append_ledger_entry(self.sid, 'role_reply', '处理完成', role_id=role_id, meta={
                'parallel_batch_id': 'old-batch', 'scope_paths': [scope], 'permission_mode': 'write',
                'changed_files': changed_files, 'scoped_changed_files': [],
            })
        reviewed_by = []

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                self.assertIn('已阻止 @1-2 审查自己在本轮的改动', instruction)
                return '完成', None
            reviewed_by.append(role['id'])
            return '<tower-verdict status="PASS">通过</tower-verdict>', None

        frame = {
            'blocked_role': self.roles['1-2'],
            'blocked_routing_meta': {'action_mode': 'review'},
            'remaining_delegations': [(self.roles['2-1'], '独立审查', False, None, False, None, {}, {'action_mode': 'review'})],
        }
        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '继续', turn_start_seq=turn_start_seq,
            resume_frame=frame, worker_executor=worker,
        ), 'completed')
        self.assertEqual(reviewed_by, ['2-1'])

    def test_paused_research_keeps_routing_and_writer_history_when_resumed(self):
        board, repo = self._flow_fixture()
        turn_start_seq = teams.append_ledger_entry(self.sid, 'user', '实现并验证')

        def worker(role, prompt, instruction):
            if role['id'] == '3-1':
                return (
                    '<tower-delegate to="2-1" mode="ops" parallel="false">排障</tower-delegate>'
                    '<tower-delegate to="1-2" mode="research" level="2-1">调研</tower-delegate>'
                    '<tower-delegate to="2-1" mode="review">自审</tower-delegate>', None,
                )
            if role['action_mode'] == 'ops':
                self.assertEqual(role['permission_mode'], 'standard')
                (repo / 'a.py').write_text('value = 1\n')
                return '完成排障', None
            raise orchestrator._HarnessUnavailablePause(role=role, host=role['host'], reason='待宿主恢复')

        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '实现并验证', turn_start_seq=turn_start_seq,
            worker_executor=worker,
        ), 'paused_checkpoint')
        checkpoint = teams.public_session_info(self.sid)['checkpoint']
        self.assertEqual(checkpoint['routing_meta'], {'level': '2-1', 'action_mode': 'research'})
        remaining = checkpoint['dynamic_remaining_delegations']
        self.assertEqual(remaining[0]['routing_meta'], {'action_mode': 'review'})

        def resumed_worker(role, prompt, instruction):
            if role['id'] == '3-1':
                self.assertIn('已阻止 @2-1 审查自己在本轮的改动', instruction)
                return '完成', None
            self.assertEqual((role['host'], role['effective_level'], role['action_mode']),
                             ('antigravity', '2-1', 'research'))
            return '完成调研', 'research-worker'

        remaining_item = remaining[0]
        frame = {
            'blocked_role': self.roles['1-2'],
            'blocked_brief': checkpoint['pending_instruction'],
            'blocked_routing_meta': checkpoint['routing_meta'],
            'remaining_delegations': [(
                self.roles[remaining_item['role_id']], remaining_item['brief'], False, None,
                False, None, {}, remaining_item['routing_meta'],
            )],
            'hops': checkpoint['dynamic_hops'],
            'handoff_logged': True,
        }
        self.assertEqual(orchestrator._run_dynamic_flow(
            board, self.sid, self.cfg, self.roles['3-1'], '继续', turn_start_seq=turn_start_seq,
            resume_frame=frame, worker_executor=resumed_worker,
        ), 'completed')

    def test_pipeline_handoffs_include_upstream_level_in_both_directions(self):
        board, _ = self._flow_fixture()
        pipeline = dict(self.cfg, mode='pipeline', max_revisions=1, roles=[
            self.roles['2-1'], dict(self.roles['2-2'], review_gate=True),
        ])
        verdicts = iter(('REVISE', 'PASS'))

        def worker(role, prompt, instruction):
            if role['id'] == '2-2':
                return f'<tower-verdict status="{next(verdicts)}">审查结论</tower-verdict>', None
            return '完成实现', None

        self.assertEqual(orchestrator._run_pipeline_flow(
            board, self.sid, pipeline, '实现并审查', worker_executor=worker,
        ), 'completed')
        handoffs = [entry['meta'] for entry in teams.list_ledger_entries(self.sid) if entry['entry_kind'] == 'handoff']
        self.assertEqual([(meta['from_role_level'], meta['role_level']) for meta in handoffs],
                         [('2-1', '2-2'), ('2-2', '2-1'), ('2-1', '2-2')])


if __name__ == '__main__':
    unittest.main()
