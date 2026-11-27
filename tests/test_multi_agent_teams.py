"""End-to-end tests for Data-Driven Multi-Agent Teams:
1. Catalog seeding, custom generic role/preset CRUD, and factory reset.
2. Sequential pipeline with REVISE bounce-back loop, pause_after checkpoint, and continue.
3. Dynamic coordinator `<tower-delegate>` handoff, cursor-based delta context sync, and `@role` direct routing.
4. In-place upgrade of an existing single-agent session, runtime roster editing, hidden child workers, and desktop hook delta sync.
"""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import team_orchestrator, teams
from tatai.core.transcripts import read_transcript
from tatai.web import handler as web_handler


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.03)
    return bool(predicate())


class MultiAgentTeamsTests(unittest.TestCase):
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

    def test_catalog_seeds_and_supports_arbitrary_custom_roles_and_reset(self):
        cat = teams.load_catalog(self.data)
        self.assertGreaterEqual(len(cat['presets']), 4)
        self.assertGreaterEqual(len(cat['roles']), 6)
        self.assertIn('codex', cat['host_hints'])
        self.assertIn('Computer Use', cat['host_hints']['codex']['harness_strengths'])

        # Save arbitrary user-defined non-hardcoded roles & preset
        custom_preset = {
            'id': 'mobile-custom',
            'name': '双端性能专项组',
            'mode': 'dynamic',
            'coordinator_role': 'ios-lead',
            'max_hops': 5,
            'max_revisions': 1,
            'roles': [
                {
                    'id': 'ios-lead',
                    'mention': 'ios-lead',
                    'name': 'iOS 性能主控',
                    'color': '#059669',
                    'host': 'claude',
                    'harness': 'cli',
                    'model': 'opus',
                    'effort': 'high',
                    'permission_mode': 'read_only',
                    'can_delegate': True,
                    'review_gate': False,
                    'pause_after': False,
                    'prompt': '分析卡顿堆栈并调度修复。',
                },
                {
                    'id': 'sql-expert',
                    'mention': 'sql-expert',
                    'name': 'SQL 索引专家',
                    'color': '#2563eb',
                    'host': 'codex',
                    'harness': 'cli',
                    'model': 'gpt-custom-future',
                    'effort': 'xhigh',
                    'permission_mode': 'write',
                    'can_delegate': False,
                    'review_gate': True,
                    'pause_after': False,
                    'prompt': '优化 SQLite 查询。',
                },
            ],
        }
        saved = teams.save_catalog({'presets': [custom_preset]}, self.data)
        self.assertEqual(len(saved['presets']), 1)
        self.assertEqual(saved['presets'][0]['roles'][1]['model'], 'gpt-custom-future')

        restored = teams.save_catalog({'action': 'reset_defaults'}, self.data)
        self.assertGreaterEqual(len(restored['presets']), 4)

    def test_pipeline_revise_bounceback_checkpoint_pause_and_resume(self):
        sid = '11111111-2222-4333-8444-555555555555'
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'claude',
            'is_team_root': True,
            'title': '架构流水线测试',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'created_by_board': True,
            'observed_by_board': True,
        }
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'arch-full')
        teams.enable_team_session(sid, cfg, data_dir=self.data)

        calls = []
        plan_rev_count = {'n': 0}

        def fake_executor(role, full_prompt, instruction_text):
            calls.append((role['mention'], full_prompt, instruction_text))
            wsid = f"aaaaaaaa-bbbb-4ccc-8ddd-{len(calls):012d}"
            if role['mention'] == 'planner':
                return (f"技术方案 v{plan_rev_count['n'] + 1}：分层解耦设计", wsid)
            if role['mention'] == 'plan-reviewer':
                plan_rev_count['n'] += 1
                if plan_rev_count['n'] == 1:
                    return ('发现并发锁顺序隐患 <tower-verdict status="REVISE">请先释放业务锁再通知事件</tower-verdict>', wsid)
                return ('方案锁顺序已修正 <tower-verdict status="PASS">架构清晰可落地</tower-verdict>', wsid)
            if role['mention'] == 'coder':
                return ('已完成全部编码与单元测试', wsid)
            if role['mention'] == 'code-reviewer':
                return ('Diff 核查无误 <tower-verdict status="PASS">全部单测通过</tower-verdict>', wsid)
            return ('done', wsid)

        team_orchestrator.start_team_turn(
            self.board, sid, prompt='重构事件总线模块', worker_executor=fake_executor
        )
        self.assertTrue(_wait_until(lambda: self.board.sessions[sid]['status'] == 'completed'))

        # Verify: planner(v1) -> plan-reviewer(REVISE) -> planner(v2) -> plan-reviewer(PASS) -> PAUSED at checkpoint!
        self.assertEqual([c[0] for c in calls], ['planner', 'plan-reviewer', 'planner', 'plan-reviewer'])
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['status'], 'paused_checkpoint')
        self.assertEqual(pub['checkpoint']['next_role_mention'], 'coder')

        # Resume checkpoint -> runs coder -> code-reviewer(PASS) -> completed!
        team_orchestrator.start_team_turn(
            self.board, sid, prompt='同意方案，开始写代码', resume_checkpoint=True, worker_executor=fake_executor
        )
        self.assertTrue(_wait_until(lambda: teams.public_session_info(sid, data_dir=self.data)['status'] == 'idle'))
        self.assertEqual(
            [c[0] for c in calls],
            ['planner', 'plan-reviewer', 'planner', 'plan-reviewer', 'coder', 'code-reviewer'],
        )

        # Coder received planner & plan-reviewer context in its delta envelope!
        coder_full_prompt = calls[4][1]
        self.assertIn('技术方案 v2', coder_full_prompt)
        self.assertIn('同意方案，开始写代码', coder_full_prompt)

        # Unified transcript strips internal `<tower-team-context>` and exposes clean handoffs + role replies
        tr = read_transcript(self.board, sid)
        for m in tr['messages']:
            self.assertNotIn('<tower-team-context>', m.get('text') or '')
        kinds = [m.get('team_meta', {}).get('kind') for m in tr['messages'] if m.get('role') == 'assistant']
        self.assertIn('handoff', kinds)
        self.assertIn('checkpoint', kinds)
        self.assertIn('role_reply', kinds)

        # Child worker IDs are tracked as hidden from sidebar
        hidden = teams.all_hidden_worker_session_ids(self.data)
        self.assertGreaterEqual(len(hidden), 4)

    def test_dynamic_delegation_cursor_delta_and_direct_mention_and_upgrade(self):
        # Start as an ordinary single-agent Antigravity session with existing conversation history!
        sid = '22222222-3333-4444-8555-666666666666'
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'native_session_id': sid,
            'title': '已有单模型会话',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
        }
        baseline = [
            {'role': 'user', 'text': '帮我写一个登录弹窗组件'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '已编写 LoginModal.jsx 初版代码'},
        ]
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'smart-hub')
        teams.enable_team_session(
            sid,
            cfg,
            baseline_messages=baseline,
            bind_role_id='coder',
            bind_worker_sid=sid,
            bind_provider='antigravity',
            bind_native_id=sid,
            data_dir=self.data,
        )

        # Bound existing `coder` already has cursor_seq == 2, while `verifier` has cursor_seq == 0
        seen_prompts = {}
        coder_turns = {'n': 0}
        verifier_sid = '33333333-4444-4555-8666-777777777777'

        def fake_executor(role, full_prompt, instruction_text):
            seen_prompts.setdefault(role['mention'], []).append(full_prompt)
            if role['mention'] == 'coder':
                coder_turns['n'] += 1
                if coder_turns['n'] == 1:
                    return (
                        '我先请实机验收官用 Computer Use 点击验证登录按钮：\n'
                        '<tower-delegate to="verifier">打开页面点击登录按钮并检查焦点态</tower-delegate>',
                        sid,
                    )
                return ('已根据实机验收结果完成全部收尾！', sid)
            if role['mention'] == 'verifier':
                return ('已通过 Computer Use 实测：登录弹窗点击正常，移动端按钮略窄 <tower-verdict status="PASS">基本可用</tower-verdict>', verifier_sid)
            return ('ok', '44444444-5555-4666-8777-888888888888')

        team_orchestrator.start_team_turn(
            self.board, sid, prompt='请验证刚才写的登录弹窗交互', worker_executor=fake_executor
        )
        self.assertTrue(_wait_until(lambda: teams.public_session_info(sid, data_dir=self.data)['status'] == 'idle'))

        # Verifier saw imported baseline history ("LoginModal.jsx 初版代码"), while Coder did NOT re-receive its own baseline!
        self.assertIn('LoginModal.jsx 初版代码', seen_prompts['verifier'][0])
        self.assertNotIn('LoginModal.jsx 初版代码', seen_prompts['coder'][0])
        self.assertEqual(coder_turns['n'], 2)

        # Direct `@verifier` user routing only invokes `verifier`, with only incremental delta!
        team_orchestrator.start_team_turn(
            self.board, sid, prompt='@verifier 再帮我测一下 Esc 关闭弹窗', worker_executor=fake_executor
        )
        self.assertTrue(_wait_until(lambda: teams.public_session_info(sid, data_dir=self.data)['status'] == 'idle'))
        self.assertEqual(coder_turns['n'], 2)  # coder was NOT invoked!
        self.assertEqual(len(seen_prompts['verifier']), 2)
        # Second verifier call only gets new delta ("已完成全部收尾"), NOT baseline again!
        self.assertNotIn('LoginModal.jsx 初版代码', seen_prompts['verifier'][1])
        self.assertIn('完成全部收尾', seen_prompts['verifier'][1])

        # And if user goes to Antigravity Desktop App directly on `sid` (`coder`), desktop hook gets verifier's latest turn!
        hook_delta = teams.consume_worker_delta_for_desktop_hook(sid, data_dir=self.data)
        self.assertIsNotNone(hook_delta)
        self.assertIn('实机验收官', hook_delta['system_message'])
        # Consuming again immediately returns None (cursor already advanced!)
        self.assertIsNone(teams.consume_worker_delta_for_desktop_hook(sid, data_dir=self.data))


if __name__ == '__main__':
    unittest.main()
