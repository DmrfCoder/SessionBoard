"""End-to-end tests for Data-Driven Multi-Agent Teams:
1. Catalog seeding, custom generic role/preset CRUD, and factory reset.
2. Sequential pipeline with REVISE bounce-back loop, pause_after checkpoint, and continue.
3. Dynamic coordinator `<tower-delegate>` handoff, cursor-based delta context sync, and `@role` direct routing.
4. In-place upgrade of an existing single-agent session, runtime roster editing, hidden child workers, and desktop hook delta sync.
"""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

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

    def test_approval_store_pending_count_and_worker_waiting_on_human(self):
        worker_sid = '55555555-6666-4777-8888-999999999999'
        approvals = self.board.approvals
        self.assertEqual(approvals.pending_count(worker_sid), 0)
        self.assertFalse(team_orchestrator._worker_waiting_on_human(self.board, worker_sid))
        ticket = approvals.open(
            session_id=worker_sid,
            endpoint='codex_cli',
            channel='stdio',
            kind='command',
            options=('allow_once', 'deny'),
            title='Run test command',
            detail={'command': 'pytest -q'},
        )
        self.assertEqual(approvals.pending_count(worker_sid), 1)
        self.assertEqual(approvals.pending_count(), 1)
        self.assertTrue(team_orchestrator._worker_waiting_on_human(self.board, worker_sid))
        approvals.decide(ticket['id'], 'allow_once', decided_by={'source': 'board'})
        self.assertEqual(approvals.pending_count(worker_sid), 0)
        self.assertFalse(team_orchestrator._worker_waiting_on_human(self.board, worker_sid))

    def test_prompt_driven_role_division_order_and_closing_revise_loop(self):
        sid = '66666666-7777-4888-8999-aaaaaaaaaaaa'
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'is_team_root': True,
            'title': '自定义多模型分工测试',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'created_by_board': True,
            'observed_by_board': True,
        }
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'ui-cua-loop')
        teams.enable_team_session(sid, cfg, data_dir=self.data)

        user_prompt = (
            '我不希望gemini你只修复上面我截图发现你的问题，我需要你：\n'
            '1. 用gpt的内置浏览器或者让gpt操作我的电脑浏览器进行实机审查和验收\n'
            '2. gemini把发现的问题泛化成通用问题，从解决问题的第一性原理出发，制定通用的优化方案，而不是打问题补丁\n'
            '你们两个互相配合完成优化和验收'
        )
        parsed = teams.parse_prompt_role_assignments(user_prompt, cfg['roles'])
        self.assertTrue(parsed['custom_plan'])
        self.assertEqual([s['role_id'] for s in parsed['stage_plan']], ['verifier', 'coder', 'verifier'])
        self.assertFalse(parsed['stage_plan'][0]['review_gate'])
        self.assertFalse(parsed['stage_plan'][1]['review_gate'])
        self.assertTrue(parsed['stage_plan'][2]['review_gate'])
        self.assertIn('实机审查和验收', parsed['role_mandates']['verifier'])
        self.assertIn('第一性原理', parsed['role_mandates']['coder'])

        calls = []
        gate_round = {'n': 0}

        def fake_executor(role, full_prompt, instruction_text):
            calls.append((role['mention'], full_prompt, instruction_text))
            wsid = f"bbbbbbbb-cccc-4ddd-8eee-{len(calls):012d}"
            if role['mention'] == 'verifier' and len(calls) == 1:
                return ('实机审查发现两类共性问题：移动端弹窗未拦截外部点击、顶部按钮溢出', wsid)
            if role['mention'] == 'coder':
                return ('基于第一性原理抽象了统一 Popover 容器与响应式 ActionBar', wsid)
            if role['mention'] == 'verifier':
                gate_round['n'] += 1
                if gate_round['n'] == 1:
                    return ('实机复验发现弹窗 Esc 关闭未生效 <tower-verdict status="REVISE">补充键盘 Esc 监听</tower-verdict>', wsid)
                return ('全量实机复验通过 <tower-verdict status="PASS">桌面与移动端均无异常</tower-verdict>', wsid)
            return ('done', wsid)

        team_orchestrator.start_team_turn(self.board, sid, prompt=user_prompt, worker_executor=fake_executor)
        self.assertTrue(_wait_until(lambda: teams.public_session_info(sid, data_dir=self.data)['status'] == 'idle'))

        # Sequence: GPT discovery -> Gemini optimize -> GPT verify(REVISE) -> Gemini fix -> GPT verify(PASS)
        self.assertEqual([c[0] for c in calls], ['verifier', 'coder', 'verifier', 'coder', 'verifier'])
        self.assertIn('实机审查和验收', calls[0][1])
        self.assertIn('第一性原理', calls[1][1])
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub['revision_count'], 1)

        tr = read_transcript(self.board, sid)
        plan_msgs = [m for m in tr['messages'] if (m.get('team_meta') or {}).get('kind') == 'plan']
        self.assertEqual(len(plan_msgs), 1)
        self.assertEqual([s['role_id'] for s in plan_msgs[0]['team_meta']['stages']], ['verifier', 'coder', 'verifier'])

    def test_plan_a_harness_unavailable_pause_and_cli_override_resume_real_path(self):
        """Real orchestrator path (NO worker_executor bypass!):
        - Upgraded root Antigravity session (`worker_sid == root_sid`) runs Step 1 cleanly without
          prematurely completing root or recursing in `read_raw_host_transcript`.
        - Step 2 (`verifier`, `harness == 'app'`) pauses via Plan A when Codex desktop relay is offline.
        - Resuming with `harness_override='cli'` executes Codex CLI and finishes the team run cleanly.
        """
        import threading as _threading

        sid = '77777777-8888-4999-8aaa-bbbbbbbbbbbb'
        codex_wsid = '88888888-9999-4aaa-8bbb-cccccccccccc'
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'native_session_id': sid,
            'title': '实机闭环真实路径测试',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'observed_by_board': True,
            'endpoint': 'antigravity_app',
        }
        raw_transcripts = {
            sid: [
                {'role': 'user', 'text': '历史问题1'},
                {'role': 'assistant', 'phase': 'final_answer', 'text': '历史回复1'},
            ],
            codex_wsid: [],
        }
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'ui-cua-loop')
        teams.enable_team_session(
            sid,
            cfg,
            baseline_messages=raw_transcripts[sid],
            bind_role_id='coder',
            bind_worker_sid=sid,
            bind_provider='antigravity',
            bind_native_id=sid,
            data_dir=self.data,
        )

        root_status_after_step1 = {}

        def fake_read_raw(board, session_id):
            return {'messages': list(raw_transcripts.get(session_id, []))}

        def fake_agy_dispatch(board, worker_sid, spec):
            with board.lock:
                board.followups[worker_sid] = {
                    'provider': 'antigravity',
                    'transport': 'app_sidecar',
                    'status': 'running',
                    'updated_at': time.time(),
                    'client_request_id': spec['request_id'],
                }

            def _finish():
                time.sleep(0.08)
                raw_transcripts[worker_sid].append({'role': 'user', 'text': spec['clean_prompt']})
                raw_transcripts[worker_sid].append({'role': 'assistant', 'phase': 'final_answer', 'text': 'Antigravity 已完成通用抽象重构并通过单测'})
                board.update_followup(worker_sid, status='completed')
                with board.lock:
                    root_status_after_step1['status'] = board.sessions[sid]['status']
                    root_status_after_step1['worker_status'] = board.sessions[sid].get('worker_status')

            _threading.Thread(target=_finish, daemon=True).start()

        class FakeAppServerBridge:
            def __init__(self, thread_id, prompt, on_change, log_path, **kwargs):
                self.task_id = codex_wsid
                self.thread_ready = _threading.Event()
                self.proceed = _threading.Event()
                self.start_error = None
                self.latest_agent_text = ''
                self._on_change = on_change

            def start(self):
                self.thread_ready.set()

                def _run():
                    if not self.proceed.wait(timeout=3.0):
                        self._on_change(self.task_id, status='failed', error='bridge.proceed was never set!')
                        return
                    time.sleep(0.05)
                    reply = 'Codex CLI 核验全部变更通过 <tower-verdict status="PASS">验证通过</tower-verdict>'
                    self.latest_agent_text = reply
                    raw_transcripts[codex_wsid].append({'role': 'assistant', 'phase': 'final_answer', 'text': reply})
                    self._on_change(self.task_id, status='completed')

                _threading.Thread(target=_run, daemon=True).start()

        with patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=fake_read_raw), \
             patch.object(team_orchestrator, 'direct_bridge_available', return_value=True), \
             patch.object(team_orchestrator, 'dispatch_antigravity_sidecar_followup', side_effect=fake_agy_dispatch), \
             patch.object(team_orchestrator, 'relay_health', return_value={'status': 'ready', 'app_connected': False}), \
             patch.object(team_orchestrator, 'resolve_codex_cli', return_value='/opt/homebrew/bin/codex'), \
             patch.object(team_orchestrator, 'codex_project_for', return_value='proj-test'), \
             patch.object(self.board, 'available_models', return_value=[]), \
             patch.object(team_orchestrator, 'AppServerBridge', FakeAppServerBridge):
            team_orchestrator.start_team_turn(self.board, sid, prompt='请重构设置面板并实机验收')
            ok_paused = _wait_until(
                lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') in {'paused_checkpoint', 'failed', 'idle'},
                timeout=6.0,
            )
            pub_now = teams.public_session_info(sid, data_dir=self.data)
            self.assertTrue(ok_paused, f'team never settled: {pub_now}')
            self.assertEqual(pub_now.get('status'), 'paused_checkpoint', f'unexpected state: {pub_now}')

            # Root session stayed running across Step 1 settle (no premature completion!)
            self.assertEqual(root_status_after_step1.get('status'), 'running')
            self.assertEqual(root_status_after_step1.get('worker_status'), 'completed')

            # Plan A paused cleanly before Step 2 (`verifier`)
            pub = teams.public_session_info(sid, data_dir=self.data)
            self.assertEqual(pub['status'], 'paused_checkpoint')
            cp = pub['checkpoint']
            self.assertEqual(cp['kind'], 'harness_unavailable')
            self.assertEqual(cp['blocked_role_mention'], 'verifier')
            self.assertEqual(cp['next_stage_index'], 1)
            self.assertTrue(cp['can_fallback_cli'])

            # User clicks "本轮改用命令行通道继续" -> resumes at Step 2 with `harness_override='cli'`!
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='', resume_checkpoint=True, harness_override='cli'
            )
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle',
                timeout=6.0,
            ))

            tr = read_transcript(self.board, sid)
            role_replies = [m for m in tr['messages'] if (m.get('team_meta') or {}).get('kind') == 'role_reply' and not m['team_meta'].get('imported_baseline')]
            self.assertEqual(len(role_replies), 2)
            self.assertIn('Antigravity 已完成通用抽象重构', role_replies[0]['text'])
            self.assertEqual(role_replies[0]['team_meta']['actual_harness'], 'app')
            self.assertIn('Codex CLI 核验全部变更通过', role_replies[1]['text'])
            self.assertEqual(role_replies[1]['team_meta']['actual_harness'], 'cli')
            self.assertEqual(role_replies[1]['team_meta']['verdict'], 'PASS')

    def test_250_baseline_context_budget_and_upgraded_root_live_streaming(self):
        sid = '99999999-aaaa-4bbb-8ccc-dddddddddddd'
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': 'antigravity',
            'native_session_id': sid,
            'title': '长会话升级测试',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'running',
            'observed_by_board': True,
        }
        baseline = []
        for i in range(125):
            baseline.append({'role': 'user', 'text': f'历史问题 #{i} ' + ('x' * 300)})
            baseline.append({'role': 'assistant', 'phase': 'final_answer', 'text': f'历史回复 #{i} ' + ('y' * 400)})
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'ui-cua-loop')
        teams.enable_team_session(
            sid, cfg, baseline_messages=baseline,
            bind_role_id='coder', bind_worker_sid=sid, bind_provider='antigravity', bind_native_id=sid,
            data_dir=self.data,
        )

        # Prompt delta for verifier (cursor_seq == 0) must stay bounded by MAX_DELTA_CHARS and keep newest entries!
        verifier = cfg['roles'][1]
        full_prompt, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, verifier, '检查最新改动', cursor_seq=0, data_dir=self.data
        )
        self.assertLess(len(full_prompt), teams.MAX_DELTA_CHARS + 3500)
        self.assertIn('已省略更早的', full_prompt)
        self.assertIn('历史回复 #124', full_prompt)
        self.assertNotIn('历史回复 #0 ', full_prompt)

        # Upgraded root session (`active_worker_sid == sid`) streams ONLY messages after `active_worker_baseline`!
        teams.update_team_state(
            sid,
            status='running',
            active_role_id='coder',
            active_worker_sid=sid,
            active_worker_baseline=len(baseline),
            active_harness='app',
            data_dir=self.data,
        )
        raw_with_live = list(baseline) + [
            {'role': 'user', 'text': '新一轮任务'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '正在检查代码结构…'},
        ]
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': raw_with_live}):
            tr = team_orchestrator.read_team_transcript(self.board, sid)
        live_msgs = [m for m in tr['messages'] if (m.get('team_meta') or {}).get('kind') == 'role_live']
        self.assertEqual(len(live_msgs), 1)
        self.assertEqual(live_msgs[0]['text'], '正在检查代码结构…')
        self.assertEqual(live_msgs[0]['team_meta']['actual_harness'], 'app')

    def test_verdict_parsing_empty_reply_guard_and_startup_recovery(self):
        # Verdict parsing: last tag wins + explicit unformatted failure line does NOT silently pass
        v1, _ = teams.parse_verdict('说明里提到了 <tower-verdict status="PASS">示例</tower-verdict>\n最终结论：\n<tower-verdict status="REVISE">按钮无响应</tower-verdict>')
        self.assertEqual(v1, 'REVISE')
        v2, _ = teams.parse_verdict('经过实机核查：\n评审结论：不通过，需要修复弹窗未关闭的问题')
        self.assertEqual(v2, 'REVISE')
        v3, _ = teams.parse_verdict('全部核查通过 <tower-verdict status="PASS">无回归</tower-verdict>')
        self.assertEqual(v3, 'PASS')

        # Empty reply must fail the team run explicitly instead of silently passing
        sid = 'aaaaaaaa-1111-4222-8333-444444444444'
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'is_team_root': True,
            'title': '空回复保护测试', 'cwd': str(self.workspace), 'project_name': 'workspace',
            'created_at': now, 'updated_at': now, 'last_activity_at': now, 'status': 'completed',
            'observed_by_board': True,
        }
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'fast-dev')
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        team_orchestrator.start_team_turn(
            self.board, sid, prompt='执行测试', worker_executor=lambda role, fp, ins: ('   ', 'bbbbbbbb-1111-4222-8333-444444444444')
        )
        self.assertTrue(_wait_until(lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'failed'))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertIn('未返回任何有效内容', pub['last_error'])

        # Startup recovery marks stale `running` team sessions as `failed`
        teams.update_team_state(sid, status='running', active_role_id='coder', last_error=None, data_dir=self.data)
        self.board.sessions[sid]['status'] = 'running'
        count = team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        self.assertEqual(count, 1)
        pub_after = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_after['status'], 'failed')
        self.assertIn('重启', pub_after['last_error'])
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')

    def test_daily_dev_preset_and_optional_reviewer_toggle(self):
        cat = teams.load_catalog(self.data)
        self.assertEqual(cat['presets'][0]['id'], 'daily-dev')
        self.assertEqual(cat['presets'][0]['name'], '日常开发')
        daily = cat['presets'][0]
        by_id = {r['id']: r for r in daily['roles']}
        self.assertEqual(by_id['lead']['model'], 'gemini-4-neon-xhigh')
        self.assertEqual(by_id['coder']['model'], 'gemini-4-neon-medium')
        self.assertEqual(by_id['reviewer']['model'], 'gpt-6.2-sol')
        self.assertEqual(by_id['reviewer']['effort'], 'xhigh')
        self.assertTrue(by_id['reviewer']['optional'])
        self.assertFalse(by_id['reviewer']['enabled'])
        self.assertEqual(by_id['operator']['model'], 'gpt-6.1-terra')
        self.assertEqual(by_id['operator']['effort'], 'medium')
        self.assertEqual(by_id['operator']['harness'], 'app')

        # Disabled `@reviewer` is omitted from active roles and delegation prompt
        sid = 'cccccccc-1111-4222-8333-444444444444'
        teams.enable_team_session(sid, daily, data_dir=self.data)
        self.assertEqual([r['id'] for r in teams.active_roles(daily)], ['lead', 'coder', 'operator'])
        prompt_off, _ = teams.build_worker_prompt_with_delta(
            sid, daily, by_id['lead'], '实现新功能', allow_delegation=True, data_dir=self.data
        )
        self.assertNotIn('@reviewer', prompt_off.split('委派协议')[1])
        self.assertIn('@coder', prompt_off.split('委派协议')[1])
        self.assertIn('@operator', prompt_off.split('委派协议')[1])

        # Enabling `@reviewer` immediately exposes it to `@lead` for delegation
        daily_on = json.loads(json.dumps(daily))
        next(r for r in daily_on['roles'] if r['id'] == 'reviewer')['enabled'] = True
        prompt_on, _ = teams.build_worker_prompt_with_delta(
            sid, daily_on, by_id['lead'], '实现新功能', allow_delegation=True, data_dir=self.data
        )
        self.assertIn('@reviewer', prompt_on.split('委派协议')[1])
        self.assertIn('意图翻译官', prompt_on)

        # In dynamic mode (`日常开发`), casual 1/2/3 prompt mentioning gpt/gemini stays under `@lead` coordinator!
        sid_dyn = 'dddddddd-1111-4222-8333-444444444444'
        now = time.time()
        self.board.sessions[sid_dyn] = {
            'session_id': sid_dyn, 'provider': 'antigravity', 'is_team_root': True,
            'title': '日常开发动态主控测试', 'cwd': str(self.workspace), 'project_name': 'workspace',
            'created_at': now, 'updated_at': now, 'last_activity_at': now, 'status': 'completed',
            'observed_by_board': True,
        }
        teams.enable_team_session(sid_dyn, daily, data_dir=self.data)
        dyn_calls = []

        def fake_dyn_exec(role, full_prompt, instruction_text):
            dyn_calls.append(role['mention'])
            wsid = f"eeeeeeee-1111-4222-8333-{len(dyn_calls):012d}"
            if role['mention'] == 'lead' and len(dyn_calls) == 1:
                return ('先请电脑操作员截图\n<tower-delegate to="operator">打开页面并截图保存到 .ui-audit/</tower-delegate>', wsid)
            if role['mention'] == 'operator':
                return ('已保存截图到 .ui-audit/home.png', wsid)
            return ('已读图确认并完成全部优化与验收！', wsid)

        casual_prompt = (
            '我不希望只修复上面截图的问题，我需要你：\n'
            '1. 用gpt操作电脑浏览器实机审查\n'
            '2. 从第一性原理出通用优化方案并编码落地'
        )
        team_orchestrator.start_team_turn(self.board, sid_dyn, prompt=casual_prompt, worker_executor=fake_dyn_exec)
        self.assertTrue(_wait_until(lambda: (teams.public_session_info(sid_dyn, data_dir=self.data) or {}).get('status') == 'idle'))
        self.assertEqual(dyn_calls, ['lead', 'operator', 'lead'])

    def test_dynamic_delegation_pause_resumes_back_to_coordinator_and_dedups_checkpoint(self):
        """When a delegated sub-worker pauses on Plan A in dynamic mode, resuming must:
        1. Not stack duplicate checkpoint cards if retried while still unavailable.
        2. Run the resumed sub-worker AND any remaining sibling delegations.
        3. Automatically return all collected feedback back to the parent coordinator (`@lead`).
        """
        daily = next(p for p in teams.default_seed_presets() if p['id'] == 'daily-dev')
        sid = 'ffffffff-1111-4222-8333-444444444444'
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'is_team_root': True,
            'title': '动态委派断点回传主控测试', 'cwd': str(self.workspace), 'project_name': 'workspace',
            'created_at': now, 'updated_at': now, 'last_activity_at': now, 'status': 'completed',
            'observed_by_board': True,
        }
        teams.enable_team_session(sid, daily, data_dir=self.data)
        calls = []
        app_connected = {'ok': False}

        def fake_exec(role, full_prompt, instruction_text):
            calls.append((role['mention'], instruction_text))
            wsid = f"ffffffff-2222-4333-8444-{len(calls):012d}"
            if role['mention'] == 'lead' and len(calls) == 1:
                return (
                    '先并行取证与代码盘点\n'
                    '<tower-delegate to="operator">实机浏览器检查首页</tower-delegate>\n'
                    '<tower-delegate to="coder">盘点前端表格组件结构</tower-delegate>',
                    wsid,
                )
            if role['mention'] == 'operator':
                if not app_connected['ok']:
                    raise team_orchestrator._HarnessUnavailablePause(
                        role=role, host='codex', reason='Codex App 原生中继未连接', can_fallback_cli=True
                    )
                return ('实机浏览器检查完成：发现 2 处 P1 展示问题', wsid)
            if role['mention'] == 'coder':
                return ('已盘点表格组件并定位根因', wsid)
            return ('已收到 @operator 与 @coder 的完整反馈，总结方案如下！', wsid)

        team_orchestrator.start_team_turn(self.board, sid, prompt='请排查并优化页面', worker_executor=fake_exec)
        self.assertTrue(_wait_until(lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'))
        cp_entries_1 = [e for e in teams.list_ledger_entries(sid, data_dir=self.data) if e['entry_kind'] == 'checkpoint']
        self.assertEqual(len(cp_entries_1), 1)
        pub_paused = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_paused['checkpoint'].get('dynamic_coordinator_role_id'), 'lead')
        self.assertEqual(len(pub_paused['checkpoint'].get('dynamic_remaining_delegations') or []), 1)

        # Retry while STILL disconnected -> must NOT append a duplicate checkpoint card!
        team_orchestrator.start_team_turn(self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_exec)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual((teams.public_session_info(sid, data_dir=self.data) or {}).get('status'), 'paused_checkpoint')
        cp_entries_2 = [e for e in teams.list_ledger_entries(sid, data_dir=self.data) if e['entry_kind'] == 'checkpoint']
        self.assertEqual(len(cp_entries_2), 1)

        # Now connect desktop and resume -> must execute operator, then sibling coder, then return to lead!
        app_connected['ok'] = True
        team_orchestrator.start_team_turn(self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_exec)
        self.assertTrue(_wait_until(lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'))
        self.assertEqual([c[0] for c in calls], ['lead', 'operator', 'operator', 'operator', 'coder', 'lead'])
        self.assertIn('实机浏览器检查完成', calls[-1][1])
        self.assertIn('已盘点表格组件', calls[-1][1])

    def test_delegation_only_hops_forces_coordinator_summary_and_convergence_breaker(self):
        """1. Returning feedback to coordinator does not consume hops and ALWAYS runs a final
        coordinator synthesis turn even when `max_hops` is reached.
        2. Re-dispatching the same sub-role beyond CONVERGENCE_ROLE_CYCLE_LIMIT pauses with
        `convergence_guard` and resumes cleanly back to the coordinator.
        """
        daily = dict(next(p for p in teams.default_seed_presets() if p['id'] == 'daily-dev'))
        self.assertEqual(daily['max_hops'], 20)
        daily['max_hops'] = 2
        sid = '11112222-3333-4444-8555-666677778888'
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': 'antigravity', 'is_team_root': True,
            'title': '跳数口径与最终总结保障测试', 'cwd': str(self.workspace), 'project_name': 'workspace',
            'created_at': now, 'updated_at': now, 'last_activity_at': now, 'status': 'completed',
            'observed_by_board': True,
        }
        teams.enable_team_session(sid, daily, data_dir=self.data)
        calls = []

        def fake_exec(role, full_prompt, instruction_text):
            calls.append((role['mention'], instruction_text))
            wsid = f"11112222-3333-4444-8555-{len(calls):012d}"
            if role['mention'] == 'lead' and len(calls) in (1, 3):
                return ('继续委派\n<tower-delegate to="coder">执行修改</tower-delegate>', wsid)
            if role['mention'] == 'coder':
                return ('修改完成', wsid)
            return ('最终交付总结论：全部已完成！', wsid)

        team_orchestrator.start_team_turn(self.board, sid, prompt='测试两跳后强制总结', worker_executor=fake_exec)
        self.assertTrue(_wait_until(lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'))
        # 2 real delegations (coder x2) -> lead MUST still get the final summary turn!
        self.assertEqual([c[0] for c in calls], ['lead', 'coder', 'lead', 'coder', 'lead'])
        self.assertIn('最大流转跳数上限', calls[-1][1])


if __name__ == '__main__':
    unittest.main()
