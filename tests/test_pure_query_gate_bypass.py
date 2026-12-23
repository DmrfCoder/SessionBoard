"""Tests for zero-side-effect pure-query / status-recap / design-review final-gate bypass."""
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, final_gate_evidence, team_orchestrator, teams
from tatai.web import handler as web_handler


PRODUCTION_MISFIRE_CASES = (
    (
        'case1_quoted_status_and_trailing_question',
        '在 22:35–22:36 之间，云端静态壳完成了新一轮同步（产物时间 22:34:34），旧资源已下线并切换至新版。 这个是你上线的吗',
        '不是我上线的，这是另一条会话同步完成并上线生效的。',
        False,
    ),
    (
        'case2_recap_inventory_without_question_mark',
        '现在给我总结下，鸿蒙的逆向分析都落地了哪些工作，还有哪些工作没有落地',
        '目前静态解析已经落地完成，动态脱壳与跨版本 Diff 还没有落地。',
        True,
    ),
    (
        'case3_multi_question_feasibility_followup',
        '整体样式我没问题了，不过我有2个问题： 1. 我试了下，复制报告链接按钮，现在是能复制上报告链接的，咋和你说的结论不一样 2. 能不能实现直接以登录人的身份，把卡片一键发送到指定飞书单聊 或群聊',
        '1. 剪贴板写入分支已生效；2. 可以以当前登录人身份直接发送卡片到指定单聊或群聊。',
        False,
    ),
    (
        'case4_pure_ui_design_review',
        '这种集成与发布类型的会话，希望可以被单独放到一个区域里，不要放到会话列表里干扰正常的会话列表，但是也要让用户能有地方看到，你设计个ui给我review',
        '以下提供集成与发布会话独立分区的设计草图与交互布局供你 review（暂未改代码或发布）。',
        True,
    ),
    (
        'case5_architecture_discussion_no_command',
        '真机这里预期后面都要使用dora云真机，没法固定，听起来AGC API 的方案可以，一百台也足够用了，我们的分析不会同时需要100台设备 我提供一个一键同步上传脚本（或工作台上传入口）把镜像推到生产机，后面的解包、版本索引、跨版本 Diff',
        '收到，按这套架构分工：你提供一键同步上传脚本把镜像推到生产机，后续解包、索引与 Diff 按云真机池调度即可。',
        True,
    ),
)


class PureQueryGateBypassTests(unittest.TestCase):
    def test_direct_watch_cleanup_keeps_only_user_text(self):
        self.assertEqual(teams.strip_async_watch_context(
            '总结进展<tower-async-watch-status source="watch">内部</tower-async-watch-status>后续'),
            '总结进展后续')
        for tail in ('<tower-async-watch-status>未闭合', '<tower-async-watch-status',
                     '<tower-async-watch-paused>未闭合'):
            self.assertEqual(teams.strip_async_watch_context('总结进展' + tail), '总结进展')
        paused = '<tower-async-watch-paused>待恢复</tower-async-watch-paused>'
        self.assertEqual(teams.strip_async_watch_context(
            '继续' + paused + '<tower-async-watch-status>截断', keep_paused=True), '继续' + paused)


    def setUp(self):
        self.cfg = teams.tiered_dev_preset()

    def test_feasibility_questions_and_readonly_research_skip_gate(self):
        for prompt in (
            'ok，现在聊下一个话题，ios、鸿蒙能不能实现类似的远程挂载的效果',
            '鸿蒙真机我连好了，你做下可行性调研',
            '调研一下远程挂载的可行性',
            '鸿蒙可否改为远程挂载',
            '能否实现远程挂载',
            '是否有可能实现远程挂载',
        ):
            with self.subTest(prompt=prompt):
                self.assertFalse(teams._has_imperative_execution_clause(prompt))
                self.assertFalse(teams.has_execution_mandate(prompt))
                self.assertTrue(teams.is_acceptance_query(prompt))
                self.assertEqual(final_gate.explain_gate_mode(self.cfg, {
                    'turn_user_prompt': prompt, 'pure_query': True,
                    'discussion_or_planning': teams.is_planning_or_discussion_prompt(prompt),
                })[0], 'skip')

    def test_execution_clauses_survive_feasibility_context(self):
        for prompt in (
            '给我改成举手表情',
            '能力同步这里显示开发机有一些异常，排查解决下',
            '闭环完成吧',
            '帮我装 vivo 并测一下',
            '按第一性原理分 3 步根治',
            '做下可行性调研，然后直接部署',
            '调研一下挂载可行性并部署',
            '能不能实现类似的效果？给我改成举手表情',
            '聊一下挂载可行性，实现一个本地原型',
            '先聊一下可行性然后直接实现原型',
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(teams._has_imperative_execution_clause(prompt))
                self.assertTrue(teams.has_execution_mandate(prompt))
                self.assertFalse(teams.is_acceptance_query(prompt))

    def test_production_misfire_prompts_classify_and_skip_gate(self):
        for label, prompt, draft, expect_planning in PRODUCTION_MISFIRE_CASES:
            with self.subTest(label=label):
                self.assertTrue(teams.is_acceptance_query(prompt), prompt)
                if expect_planning:
                    self.assertTrue(teams.is_planning_or_discussion_prompt(prompt), prompt)
                self.assertEqual(teams.extract_user_acceptance_items(prompt), [], prompt)

                pure_query = teams.is_acceptance_query(prompt)
                discussion_or_planning = pure_query or teams.is_planning_or_discussion_prompt(prompt)
                self.assertFalse(
                    final_gate.has_heavy_delivery_request(
                        turn_user_prompt=prompt,
                        pure_query=discussion_or_planning,
                    ),
                    prompt,
                )

                claims = final_gate_evidence.detect_heavy_ops(draft)
                turn_ctx = {
                    'turn_read_only': False,
                    'turn_user_prompt': prompt,
                    'executed_roles': [],
                    'changed_files': [],
                    'workspace_changed': False,
                    'turn_committed': False,
                    'previous_rejection': False,
                    'explicit_full_verification': False,
                    'acceptance_items': [],
                    'pure_query': pure_query,
                    'discussion_or_planning': discussion_or_planning,
                    'heavy_delivery_request': False,
                    'has_evidenced_heavy_delivery': False,
                    'heavy_delivery': final_gate.has_heavy_delivery_signal(
                        turn_user_prompt=prompt,
                        draft=draft,
                        pure_query=pure_query,
                    ),
                    'has_unbacked_heavy_claim': bool(claims),
                    'prior_tree_verified': True,
                }
                mode, reason = final_gate.explain_gate_mode(self.cfg, turn_ctx)
                self.assertEqual(mode, 'skip', (label, mode, reason, claims))
                self.assertIn(reason, ('pure_query', 'discussion_or_planning'))

    def test_case1_draft_third_party_attribution_has_no_unbacked_claim_and_skips(self):
        prompt = '云端同步是你上线的吗？'
        draft = '不是我上线的，这是另一条会话同步完成的。'
        self.assertTrue(teams.is_acceptance_query(prompt))
        claims = final_gate_evidence.detect_heavy_ops(draft)
        self.assertEqual(claims, [])
        turn_ctx = {
            'executed_roles': [],
            'changed_files': [],
            'workspace_changed': False,
            'turn_committed': False,
            'acceptance_items': [],
            'pure_query': True,
            'discussion_or_planning': True,
            'heavy_delivery_request': False,
            'has_evidenced_heavy_delivery': False,
            'has_unbacked_heavy_claim': bool(claims),
            'heavy_delivery': True,
        }
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, turn_ctx), ('skip', 'pure_query'))

    def test_imperative_delivery_commands_remain_blocked_and_fail_up(self):
        imperative_prompts = (
            '帮我修复这个bug',
            '部署上线',
            '打包安装',
            '给我出一版预览html',
            '落地这个方案',
            '把代码commit并推送',
            '开始实施',
            '继续推进',
            '认可',
            '确认',
            '发布',
            '修复bug',
            '我觉得可以，按这个来',
            '听起来方案可以，开始做吧',
            '精简一下代码并重构',
            '精简一下代码',
            '把这段代码精简下',
        )
        for prompt in imperative_prompts:
            with self.subTest(prompt=prompt):
                self.assertFalse(teams.is_acceptance_query(prompt), prompt)
                self.assertFalse(teams.is_planning_or_discussion_prompt(prompt), prompt)

        for delivery_prompt in ('请帮我上线', '部署上线'):
            with self.subTest(delivery_prompt=delivery_prompt):
                self.assertFalse(final_gate.has_heavy_delivery_request(turn_user_prompt=delivery_prompt))
                self.assertTrue(teams.has_execution_mandate(delivery_prompt))
                self.assertEqual(final_gate.explain_gate_mode(self.cfg, {'turn_user_prompt': delivery_prompt})[0], 'light')

        # Real delivery requests run the lightweight input-vs-output gate regardless of heavy_delivery_request.
        for heavy_req in (True, False):
            with self.subTest(heavy_delivery_request=heavy_req):
                ctx = {
                    'turn_user_prompt': '部署上线',
                    'executed_roles': [],
                    'changed_files': [],
                    'workspace_changed': False,
                    'turn_committed': False,
                    'acceptance_items': [],
                    'pure_query': False,
                    'discussion_or_planning': False,
                    'heavy_delivery_request': heavy_req,
                    'has_evidenced_heavy_delivery': False,
                    'has_unbacked_heavy_claim': True,
                    'heavy_delivery': True,
                }
                self.assertEqual(
                    final_gate.explain_gate_mode(self.cfg, ctx),
                    ('light', 'delivery_review'),
                )

    def test_pure_query_never_gates_even_with_pending_items_while_delivery_activity_gates_light(self):
        pending_items = [{'item_key': 'k1', 'required': True, 'status': 'pending'}]
        base_ctx = {
            'pure_query': True,
            'discussion_or_planning': True,
            'heavy_delivery_request': False,
            'has_evidenced_heavy_delivery': False,
            'has_unbacked_heavy_claim': True,
            'heavy_delivery': True,
        }
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**base_ctx, 'acceptance_items': pending_items}),
            ('skip', 'pure_query'),
        )
        for activity in (
            {'executed_roles': ['ops']},
            {'changed_files': ['tatai/core/teams.py']},
            {'workspace_changed': True},
            {'turn_committed': True},
        ):
            with self.subTest(activity=activity):
                mode, reason = final_gate.explain_gate_mode(
                    self.cfg, {'acceptance_items': [], 'pure_query': False, **activity},
                )
                self.assertEqual((mode, reason), ('light', 'delivery_review'), (activity, mode, reason))

    def test_production_qa_recap_inventory_status_and_conditional_user_action_prompts(self):
        qa_prompts = (
            '当前设备安装了哪些和逆向相关的skill',
            '测试阻塞点在哪',
            '我已经部署了，你看下生效没',
            '我要先上线是吧，上线之后你才能评测',
            '我已经合入了，你看下状态如何',
            '本机 mac 自你的优化生效后的流量降下来了吗',
            '目前已经发布上线了，你看下服务端下载完ios的固件了吗',
            '回到 skill 建设主线，总结一下当前进展',
        )
        for prompt in qa_prompts:
            with self.subTest(prompt=prompt):
                self.assertTrue(teams.is_acceptance_query(prompt), prompt)
                self.assertEqual(teams.extract_user_acceptance_items(prompt), [], prompt)
                self.assertFalse(
                    final_gate.has_heavy_delivery_request(turn_user_prompt=prompt, pure_query=True),
                    prompt,
                )

        # Standalone observed context and deferred user-action question without pure_query override.
        self.assertFalse(teams._has_imperative_execution_clause('我已经合入了'))
        self.assertFalse(
            final_gate.has_heavy_delivery_request(turn_user_prompt='我要先上线是吧，上线之后你才能评测')
        )

    def test_prior_tree_verified_without_activity_or_closeout_claim_skips(self):
        pending_items = [{'item_key': 'k1', 'required': True, 'status': 'pending'}]
        ctx = {
            'prior_tree_verified': True,
            'executed_roles': [],
            'changed_files': [],
            'workspace_changed': False,
            'turn_committed': False,
            'acceptance_items': pending_items,
            'claims_completion': False,
            'explicit_closing_request': False,
        }
        self.assertEqual(final_gate.explain_gate_mode(self.cfg, ctx), ('skip', 'consultation_or_no_task'))
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**ctx, 'explicit_closing_request': True}),
            ('light', 'delivery_review'),
        )
        self.assertEqual(
            final_gate.explain_gate_mode(self.cfg, {**ctx, 'executed_roles': ['ops']}),
            ('light', 'delivery_review'),
        )
        self.assertFalse(
            final_gate.has_heavy_delivery_signal(
                draft='上线后能直接在客户端监控里看到热启单独的请求量与成功率',
            )
        )
        self.assertFalse(final_gate.has_heavy_delivery_signal(draft='新版本上线成功'))


class AuditClosingReplyPureQueryE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
            patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _init_git_repo(self):
        env = {
            'GIT_AUTHOR_NAME': 'Test',
            'GIT_AUTHOR_EMAIL': 't@example.com',
            'GIT_COMMITTER_NAME': 'Test',
            'GIT_COMMITTER_EMAIL': 't@example.com',
            'PATH': '/usr/bin:/bin:/usr/local/bin',
        }
        subprocess.run(['git', '-C', str(self.workspace), 'init'], check=True, capture_output=True, env=env)
        (self.workspace / 'README.md').write_text('init\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.workspace), 'add', 'README.md'], check=True, capture_output=True, env=env)
        subprocess.run(['git', '-C', str(self.workspace), 'commit', '-m', 'init'], check=True, capture_output=True, env=env)

    def test_zero_effect_pure_query_skips_gate_despite_historical_goal_and_draft_mentions(self):
        self._init_git_repo()
        root_sid = 'pure-qa-e2e-skip'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        turn_seq = teams.append_ledger_entry(
            root_sid, 'user', '目前已经发布上线了，你看下服务端下载完ios的固件了吗',
        )
        draft = (
            '41.4.0 已上线实验，本机 Mac 昨晚 22:47 重启生效至今已连续运行约 11 小时；'
            '| Skill 名称 | 核心用途 | 已安装环境 |\n'
            '上线后能直接在客户端监控里看到热启单独的请求量与成功率。'
        )
        with patch.object(final_gate, 'evaluate', side_effect=AssertionError('gate must skip')) as mock_eval:
            audit = team_orchestrator._audit_closing_reply(
                self.board, root_sid, cfg, roles['3-1'],
                {'clean_reply': draft, 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                teams.normalize_final_gate(cfg['final_gate']), str(self.workspace),
                user_goal='请修复并全链路端到端验证后部署上线',
                turn_user_text='目前已经发布上线了，你看下服务端下载完ios的固件了吗',
                turn_start_seq=turn_seq, initial_workspace={}, round_number=1, stop_event=Event(),
            )
        self.assertIsNone(audit)
        mock_eval.assert_not_called()

    def test_novel_zero_obligation_conversational_turns_skip_gate_structurally(self):
        self._init_git_repo()
        root_sid = 'novel-zero-obligation-e2e-skip'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        draft = '41.4.0 已上线、昨晚 22:47 重启生效、已安装环境'
        novel_prompts = (
            '帮我压缩成 3 条要点',
            '阅读理解下这篇文档',
            '阅读理解下https://example.com/doc这篇文档',
            '太长了，背景和进展各自只要一两句话',
            '我要同步周报，你给我言简意赅地介绍清楚本项目的背景、当前进展',
            '给我用背景、现状的方式，各自一句话介绍清楚',
            '进展这里，要讲清楚当前的效果和能力、未解决的问题',
            '当前能力与线上整体表现、未解决问题再给我精简下，只要最核心的结论，冗余修饰和描述不要',
        )
        for prompt in novel_prompts:
            with self.subTest(prompt=prompt):
                turn_seq = teams.append_ledger_entry(root_sid, 'user', prompt)
                with patch.object(final_gate, 'evaluate', side_effect=AssertionError('gate must skip')) as mock_eval:
                    audit = team_orchestrator._audit_closing_reply(
                        self.board, root_sid, cfg, roles['3-1'],
                        {'clean_reply': draft, 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                        teams.normalize_final_gate(cfg['final_gate']), str(self.workspace),
                        user_goal='请修复并全链路端到端验证后部署上线',
                        turn_user_text=prompt,
                        turn_start_seq=turn_seq, initial_workspace={}, round_number=1, stop_event=Event(),
                    )
                self.assertIsNone(audit, prompt)
                mock_eval.assert_not_called()

    def test_real_delivery_turn_triggers_light_task_delivery_gate(self):
        self._init_git_repo()
        root_sid = 'delivery-unbacked-claim-light'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True)
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.workspace), 'status': 'running',
        }
        roles = {r['id']: r for r in teams.active_roles(cfg)}
        for prompt, user_goal in (
            ('帮我部署上线', '请修复并部署上线'),
            ('继续推进', '请修复并部署上线'),
            ('确认', '请修复并部署上线'),
        ):
            with self.subTest(prompt=prompt):
                turn_seq = teams.append_ledger_entry(root_sid, 'user', prompt)
                with patch.object(final_gate, 'evaluate', return_value={
                    'verdict': 'REJECT', 'summary': 'missing receipts', 'hard_issues': [], 'advisory_notes': [],
                }) as mock_eval:
                    audit = team_orchestrator._audit_closing_reply(
                        self.board, root_sid, cfg, roles['3-1'],
                        {'clean_reply': '已完成本机安装并部署上线。', 'changed_files': [], 'reply_meta': {'host': 'antigravity'}},
                        teams.normalize_final_gate(cfg['final_gate']), str(self.workspace),
                        user_goal=user_goal,
                        turn_user_text=prompt,
                        turn_start_seq=turn_seq, initial_workspace={}, round_number=1, stop_event=Event(),
                    )
                self.assertIsNotNone(audit)
                self.assertEqual(audit['gate_tier'], 'light')
                self.assertEqual(audit['tier_reason'], 'delivery_review')
                self.assertEqual(mock_eval.call_args.kwargs['gate_tier'], 'light')


if __name__ == '__main__':
    unittest.main()
