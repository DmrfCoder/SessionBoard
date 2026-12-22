from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import final_gate, goal_ledger, team_orchestrator, teams


class TeamGoalLedgerIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name) / 'data'
        self.repo = Path(temporary.name) / 'workspace'
        self.repo.mkdir()
        data_patch = patch.object(paths, 'DATA_DIR', self.data)
        data_patch.start()
        self.addCleanup(data_patch.stop)
        self.sid = 'team-goal-ledger-session'
        self.cfg = teams.validate_team_config(teams.tiered_dev_preset())
        self.cfg['final_gate']['enabled'] = False
        teams.enable_team_session(self.sid, self.cfg, virtual_root=True)
        self.coord = next(role for role in self.cfg['roles'] if role['id'] == '3-1')
        self.board = Mock(
            lock=threading.RLock(),
            sessions={self.sid: {'cwd': str(self.repo), 'provider': 'antigravity'}},
            followups={}, data_dir=self.data, _feishu_service=None,
            worktree_dispatch_lock=None, worktree_store=None, _hook_policy_diagnostics=(),
        )

    def test_coordinator_keeps_north_star_above_the_latest_subtask(self):
        goal = '所有设备上的未读状态刷新后保持一致'
        interruption = '先修复移动端样式错位'
        goal_ledger.add_item(self.sid, 'north_star', goal)
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.sid, self.cfg, self.coord, interruption, user_goal=interruption,
            is_coordinator=True,
        )
        self.assertLess(prompt.index(goal), prompt.index('当轮最新用户指令'))
        self.assertTrue(prompt.endswith(interruption))
        self.assertNotIn('本轮用户原始总目标', prompt)

    def test_rotation_hands_over_every_pending_message_and_latest_contract(self):
        goal = '所有设备上的未读状态刷新后保持一致'
        pending = ['临时任务只修移动端样式', '同时保留原来的已读判断', '顺手补一条平板回归']
        goal_ledger.add_item(self.sid, 'north_star', goal)
        for i, message in enumerate(pending):
            goal_ledger.record_user_message(self.sid, message, request_id=f'pending-{i}')
        seq = teams.append_ledger_entry(self.sid, 'user', pending[-1])
        teams.append_ledger_entry(self.sid, 'spec', '旧版契约', role_id=self.coord['id'])
        spec = '仅修改移动端布局，保留已读规则并验证平板刷新'
        teams.append_ledger_entry(self.sid, 'spec', spec, role_id=self.coord['id'])
        teams.bind_worker_session(self.sid, self.coord['id'], 'old-coordinator', self.coord['host'])
        captured = Mock(return_value=('收到，继续执行。', None))
        result = team_orchestrator._execute_role_attempt(
            self.board, self.sid, self.cfg, self.coord, '接续上一位主控',
            allow_delegation=True, dynamic_controller=True, turn_start_seq=seq,
            force_rotate_reason='test_rotation', worker_executor=captured, stop_event=threading.Event(),
        )
        self.assertTrue(result['reply_meta']['session_rotated'])
        prompt = captured.call_args.args[1]
        order = [prompt.index(fragment) for fragment in [
            '会话目标账本', goal, *pending, '原始发言索引',
            '换脑交接 · 当前有效架构施工契约', spec, '换脑交接提示',
        ]]
        self.assertEqual(order, sorted(order))

    def test_stage_pass_keeps_older_unverified_north_star_visible(self):
        teams.upsert_acceptance_items(self.sid, ['所有设备刷新后仍显示同一状态'])
        item, = teams.list_acceptance_items(self.sid)
        pass_seq = teams.append_ledger_entry(self.sid, 'gate', '阶段已完成', meta={'gate_verdict': 'PASS'})
        latest_seq = teams.append_ledger_entry(self.sid, 'user', '修复移动端布局')
        active = teams.filter_active_turn_acceptance_items(
            teams.list_acceptance_items(self.sid), turn_start_seq=latest_seq,
            substantive_new_goal=True, last_closed_seq=pass_seq, last_closed_at=float('inf'),
        )
        self.assertEqual(active, [item])
        self.assertEqual(item['kind'], 'north_star')
        self.assertIn('verified_tree_sha', item)
        public = teams.public_session_info(self.sid)
        self.assertEqual(public['goal_ledger']['items'][0]['item_key'], item['item_key'])
        self.assertIn(item['text'], teams.format_acceptance_block(self.sid))
        self.assertTrue(teams.waive_acceptance_item(self.sid, item['item_key'], '用户确认'))
        self.assertEqual(teams.filter_active_turn_acceptance_items(teams.list_acceptance_items(self.sid)), [])
        self.assertTrue(teams.reopen_acceptance_item(self.sid, item['item_key']))
        teams.apply_gate_acceptance_updates(
            self.sid, [{'item_key': item['item_key'], 'status': 'passed', 'evidence': '测试通过'}],
        )
        self.assertEqual(teams.list_acceptance_items(self.sid)[0]['status'], 'passed')
        self.assertTrue(teams.delete_acceptance_item(self.sid, item['item_key']))
        self.assertEqual(teams.list_acceptance_items(self.sid), [])

    def test_human_turn_records_original_without_extracting_keywords_or_assistant_tags(self):
        original = '我们以前要求必须做全链路真机验收，这次请先解释原因'
        self.assertEqual(teams.extract_user_acceptance_items(original), [])
        previous_reply = '上一轮解释了两个不同的入口。'
        teams.append_ledger_entry(self.sid, 'role_reply', previous_reply, role_id=self.coord['id'])
        thread_api = Mock(wraps=threading)
        thread_api.Thread.side_effect = lambda *, target, **_: Mock(start=target)
        with patch.object(team_orchestrator, 'threading', thread_api), \
             patch.object(team_orchestrator, '_ensure_native_resume_watcher'), \
             patch.object(team_orchestrator, '_dispatch_next_team_followup'), \
             patch.object(team_orchestrator, 'persist_observed'), \
             patch.object(goal_ledger, 'schedule_distill') as schedule:
            team_orchestrator.start_team_turn(
                self.board, self.sid, prompt=original, request_id='human-1',
                worker_executor=lambda *_: (
                    '旧规则的原因如下。<tower-acceptance><item>这个标签不能立项</item></tower-acceptance>',
                    None,
                ),
            )
        self.assertIsNone(self.board.followups[self.sid]['error'])
        schedule.assert_called_once()
        self.assertEqual(schedule.call_args.kwargs['cwd'], str(self.repo))
        view = goal_ledger.get_session_ledger(self.sid)
        self.assertEqual(view['items'], [])
        message, = view['pending_messages']
        self.assertEqual(
            (message['text'], message['source'], message['request_id'], message['assistant_context']),
            (original, 'team', 'human-1', previous_reply),
        )

    def test_mid_turn_followup_uses_the_same_ledger_and_request_id(self):
        prompt = '中途补充：横竖屏切换后也要保持已读状态'
        spec = {'request_id': 'during-1', 'intent_text': prompt, 'clean_prompt': prompt}
        context = team_orchestrator._TeamRunContext(threading.Event(), 'dynamic')
        with patch.object(team_orchestrator, '_active_run', return_value=context), \
             patch.object(team_orchestrator, '_mid_turn_mode', return_value='wake_coordinator'), \
             patch.object(goal_ledger, 'schedule_distill') as schedule:
            result = team_orchestrator.send_team_mid_turn_followup(self.board, self.sid, spec)
            duplicate = team_orchestrator.send_team_mid_turn_followup(self.board, self.sid, spec)
        self.assertEqual(result, duplicate)
        schedule.assert_called_once()
        message, = goal_ledger.get_session_ledger(self.sid)['pending_messages']
        self.assertEqual((message['request_id'], message['text']), ('during-1', prompt))

    def audit(self, draft, *, turn_seq=None, prompt='请核对并完成统一目标卡的全部验收', **options):
        self.cfg['final_gate']['enabled'] = True
        if turn_seq is None:
            turn_seq = teams.append_ledger_entry(self.sid, 'user', prompt)
        return team_orchestrator._audit_closing_reply(
            self.board, self.sid, self.cfg, self.coord,
            {'clean_reply': draft, 'changed_files': [], 'reply_meta': {'host': self.coord['host']}},
            self.cfg['final_gate'], str(self.repo), user_goal=prompt, turn_user_text=prompt,
            turn_start_seq=turn_seq, initial_workspace={}, round_number=1, stop_event=None,
            **options,
        )

    def gate_model(self, *responses):
        return self.enterContext(patch.object(
            final_gate, 'run_readonly_structured_call', side_effect=responses,
        ))

    def enable_gate(self):
        self.cfg['final_gate']['enabled'] = True
        self.enterContext(patch.object(final_gate, 'resolve_gate_target', side_effect=lambda *_, **kwargs: {
            'host': 'codex', 'model': 'test-model', 'effort': 'low',
            'gate_tier': kwargs['gate_mode'], 'same_family_fallback': False,
        }))

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True)

    @staticmethod
    def passing(*updates):
        return {'verdict': 'PASS', 'summary': '核对完成', 'hard_issues': [], 'item_updates': list(updates)}

    def test_dirty_workspace_expires_old_pass_and_real_receipt_rebinds_version(self):
        self.enable_gate()
        self.git('init')
        target = self.repo / 'engine.py'
        target.write_text('mode = 1\n')
        self.git('add', 'engine.py')
        self.git('-c', 'user.name=Tower Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'baseline')
        cwd = str(self.repo)
        head = team_orchestrator._git_head_sha(cwd)
        clean_tree = team_orchestrator._git_tree_sha(cwd)
        item = goal_ledger.add_item(self.sid, 'north_star', '两设备状态一致', item_key='verify')
        teams.apply_gate_acceptance_updates(
            self.sid, [{'item_key': item['item_key'], 'status': 'passed', 'evidence': '旧版本两设备通过'}],
            verified_tree_sha=clean_tree, verified_seq=1,
        )
        target.write_text('mode = 2\n')
        turn = teams.append_ledger_entry(self.sid, 'user', '请完整验收并结案')
        seq = teams.append_ledger_entry(
            self.sid, 'role_reply', '运行双设备一致性用例，2/2 通过，退出码 0。',
            role_id='2-1', meta={'permission_mode': 'write', 'changed_files': ['engine.py']},
        )
        verdict = self.passing({'item_key': 'verify', 'status': 'passed', 'evidence': f'回执 #{seq} 双设备 2/2 通过'})
        model = self.gate_model(verdict)
        self.assertEqual(
            self.audit('总目标已全部完成。', turn_seq=turn, turn_start_head=head)['gate_verdict'], 'PASS',
        )
        payload = json.loads(model.call_args.args[2].split('\n\n')[-1])
        self.assertEqual(payload['goal_ledger']['north_stars'][0]['status'], 'stale')
        self.assertEqual(payload['receipts'][0]['seq'], seq)
        updated, = teams.list_acceptance_items(self.sid)
        self.assertEqual((updated['status'], updated['verified_seq']), ('passed', seq))
        self.assertNotEqual(updated['verified_tree_sha'], clean_tree)
        self.assertEqual(updated['verified_tree_sha'], payload['goal_ledger']['current_tree_sha'])

    def test_full_closeout_recovers_direct_role_receipt_after_the_latest_write(self):
        self.enable_gate()
        goal_ledger.add_item(self.sid, 'north_star', '两台设备状态同步', item_key='sync')
        teams.append_ledger_entry(self.sid, 'user', '@2-1 初测两台设备同步')
        old = teams.append_ledger_entry(
            self.sid, 'role_reply', '旧版本双设备用例通过。', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'read_only'},
        )
        teams.append_ledger_entry(self.sid, 'user', '@2-1 修复同步逻辑')
        write = teams.append_ledger_entry(
            self.sid, 'role_reply', '已修复同步逻辑。', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'write', 'changed_files': ['sync.py']},
        )
        teams.append_ledger_entry(self.sid, 'user', '@2-1 回归两台设备状态同步')
        latest = teams.append_ledger_entry(
            self.sid, 'role_reply', '新版本双设备实测 2/2 通过，退出码 0。', role_id='2-1',
            meta={'is_coordinator': False, 'permission_mode': 'read_only'},
        )
        turn = teams.append_ledger_entry(self.sid, 'user', '@3-1 按已有回执完整验收并结案')
        model = self.gate_model(self.passing({
            'item_key': 'sync', 'status': 'passed', 'evidence': f'回执 #{latest} 双设备 2/2 通过',
        }))

        audit = self.audit('所有总目标已完成。', turn_seq=turn, prompt='按已有回执完整验收并结案')

        self.assertEqual((audit['gate_tier'], audit['gate_verdict']), ('full', 'PASS'))
        payload = json.loads(model.call_args.args[2].split('\n\n')[-1])
        self.assertEqual([row['seq'] for row in payload['receipts']], [write, latest])
        self.assertNotIn(old, [row['seq'] for row in payload['receipts']])
        self.assertIn('实测 2/2 通过', payload['receipts'][-1]['reply'])
        verified, = goal_ledger.get_session_ledger(self.sid)['items']
        self.assertEqual((verified['status'], verified['verified_seq']), ('passed', latest))

    def test_light_only_closes_stage_and_full_rejects_unsupported_completion(self):
        self.enable_gate()
        item = goal_ledger.add_item(self.sid, 'north_star', '所有设备同步状态', item_key='sync')
        goal_ledger.add_item(self.sid, 'constraint', '保留原有已读判断')
        unbacked = {'item_key': item['item_key'], 'status': 'passed', 'evidence': '回执 #987 已验证'}
        model = self.gate_model(self.passing(unbacked), self.passing(unbacked))
        light = self.audit('已修正布局。设备间状态同步仍待验证。', prompt='请修复移动端布局')
        self.assertEqual((light['gate_tier'], light['gate_verdict']), ('light', 'PASS'))
        payload = json.loads(model.call_args.args[2].split('\n\n')[-1])
        self.assertIn('active_goal_ledger', payload)
        self.assertNotIn('receipts', payload)
        full = self.audit('全部任务已完成，已完全闭环。')
        self.assertEqual((full['gate_tier'], full['gate_verdict']), ('full', 'REJECT'))
        self.assertEqual(full['hard_issues'][0]['category'], 'unmet_criterion')
        self.assertEqual(teams.list_acceptance_items(self.sid)[0]['status'], 'pending')

    def test_catchup_failure_pauses_and_explicit_resume_retries_with_all_originals(self):
        self.enable_gate()
        original = ['请验证所有设备同步', '第二条原话不得截掉' + '甲' * 360, '还要保留已读判断']
        for text in original:
            goal_ledger.record_user_message(self.sid, text)
        model = self.gate_model(self.passing())
        view = goal_ledger.get_session_ledger(self.sid)
        with patch.object(goal_ledger, 'catch_up_sync', return_value={**view, 'distill_error': '测试超时'}) as catch:
            first = self.audit('已完成布局调整，设备同步仍待验证。')
            self.assertEqual(first['gate_verdict'], 'PAUSED')
            model.assert_not_called()
            state = teams.get_team_session(self.sid)['state']
            self.assertEqual(state['status'], 'paused_checkpoint')
            checkpoint = state['checkpoint']
            self.assertEqual(checkpoint['kind'], 'goal_ledger_catchup_failed')
            self.assertIn('测试超时', checkpoint['reason'])
            self.assertLess(len(checkpoint['pending_messages'][1]['text']), len(original[1]))
            visible = teams.list_ledger_entries(self.sid)[-1]['text']
            self.assertTrue(all(text in visible for text in original))
            teams.update_team_session_config(self.sid, self.cfg)
            thread_api = Mock(wraps=threading)
            thread_api.Thread.side_effect = lambda *, target, **_: Mock(start=target)
            with patch.object(team_orchestrator, 'threading', thread_api), \
                 patch.object(team_orchestrator, '_ensure_native_resume_watcher'), \
                 patch.object(team_orchestrator, '_dispatch_next_team_followup'), \
                 patch.object(team_orchestrator, 'persist_observed'):
                team_orchestrator.start_team_turn(
                    self.board, self.sid, resume_checkpoint=True, expected_checkpoint_id=checkpoint['checkpoint_id'],
                    worker_executor=lambda *_: ('已完成布局调整，设备同步仍待验证。', None),
                )
            self.assertIsNone(self.board.followups[self.sid]['error'])
        self.assertEqual(catch.call_count, 2)
        self.assertEqual(catch.call_args.kwargs['timeout'], 45.0)
        self.assertEqual(teams.get_team_session(self.sid)['state']['final_gate_state']['gate_verdict'], 'PASS')
        payload = json.loads(model.call_args.args[2].split('\n\n')[-1])
        self.assertEqual([row['text'] for row in payload['goal_ledger']['pending_goal_messages']], original)

    def test_second_rotation_appends_drift_reminder_and_progress_resets_it(self):
        first = goal_ledger.add_item(self.sid, 'north_star', '所有设备的未读状态一致')
        goal_ledger.add_item(self.sid, 'north_star', '横屏切换后保持状态')
        seq = teams.append_ledger_entry(self.sid, 'user', '继续处理')
        captured = Mock(return_value=('收到，继续执行。', None))
        for rotation in range(3):
            teams.bind_worker_session(self.sid, self.coord['id'], f'coordinator-{rotation}', self.coord['host'])
            if rotation == 2:
                teams.apply_gate_acceptance_updates(self.sid, [
                    {'item_key': first['item_key'], 'status': 'passed', 'evidence': '两设备实测通过'},
                ])
                self.assertEqual(goal_ledger.get_session_ledger(self.sid)['north_star_progress_turns'], 0)
            team_orchestrator._execute_role_attempt(
                self.board, self.sid, self.cfg, self.coord, '按账本继续处理',
                allow_delegation=True, dynamic_controller=True, turn_start_seq=seq,
                force_rotate_reason='test_rotation', worker_executor=captured, stop_event=threading.Event(),
            )
            prompt = captured.call_args.args[1]
            if rotation == 1:
                self.assertTrue(prompt.endswith(team_orchestrator._GOAL_DRIFT_REMINDER))
            else:
                self.assertNotIn('【目标自检】', prompt)
