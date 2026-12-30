"""End-to-end tests for Data-Driven Multi-Agent Teams:
1. Catalog seeding, custom generic role/preset CRUD, and factory reset.
2. Sequential pipeline with REVISE bounce-back loop, pause_after checkpoint, and continue.
3. Dynamic coordinator `<tower-delegate>` handoff, cursor-based delta context sync, and `@role` direct routing.
4. In-place upgrade of an existing single-agent session, runtime roster editing, hidden child workers, and desktop hook delta sync.
"""
import json
import sqlite3
from functools import partial
from contextlib import closing
from pathlib import Path
import sys
import tempfile
from threading import Barrier, Event, Lock
from threading import enumerate as enumerate_threads
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import app_native_bridge
import followup_outbox
import session_hosts
from read_session import concise_messages
from tatai import paths
from tatai.core import board as core_board
from tatai.core import final_gate, goal_ledger, hook_bridge, team_orchestrator, teams
from tatai.core.events import content_stamp
from tatai.core.transcripts import read_transcript
from tatai.hosts.antigravity import app as agy_app
from tatai.web import handler as web_handler, routes


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.03)
    return bool(predicate())


class OralAcceptanceQueryTests(unittest.TestCase):
    def test_oral_questions_do_not_create_acceptance_items(self):
        for query in (
            '这个是你复核验收过的嘛', '你验收过嘛', '这版已经上线了嘛',
            '这是按新方案改的嘛', '你打算直接部署嘛，验收必须通过',
            '那就按这个改嘛？', '能不能按这套方案执行嘛', '如何按上述方案推进嘛',
            '改好了嘛', '修好了嘛', '部署完了嘛', '上线了嘛', '跑通了嘛',
            '验收过的嘛', '开始改了嘛', '可以这样改嘛', '可以开始改嘛',
            '能直接改嘛', '要直接部署嘛', '你是打算直接改嘛',
            '帮我修一下嘛？', '直接开始改嘛?', '部署完了嘛！',
        ):
            with self.subTest(query=query):
                self.assertTrue(teams.is_acceptance_query(query))
                self.assertTrue(teams.is_discussion_noise_acceptance_item(query))
                self.assertFalse(teams.has_execution_mandate(query))
                self.assertEqual(teams.extract_user_acceptance_items(query), [])

    def test_imperative_requests_remain_execution_instructions(self):
        for request in (
            '帮我修掉嘛', '那就按这个改嘛', '按这套方案来做嘛', '就按此执行嘛',
            '按上述方案推进嘛', '就按这套方案落地嘛', '开始执行嘛',
            'ok，开始落地，落地完之后进行回测和验收',
            '把这个报错修掉并上线', '你给我端到端验收下', '那就改呗',
        ):
            with self.subTest(request=request):
                self.assertFalse(teams.is_acceptance_query(request))
        request = '耗时必须在30秒以内，就按这套方案落地嘛'
        self.assertTrue(teams.has_execution_mandate(request))
        self.assertEqual(teams.extract_user_acceptance_items(request), [])

    def test_oral_and_bare_commands_use_the_same_execution_boundary(self):
        for request in (
            '直接开始改', '直接开始改嘛', '直接开始改吧', '直接开始改嘛！',
            '帮我修一下嘛', '那就按这个方案改嘛', '把这个报错修掉嘛',
            '直接部署上线嘛', '按这套方案来做嘛', '开始执行嘛', '修一下登录页嘛',
        ):
            with self.subTest(request=request):
                self.assertFalse(teams.is_acceptance_query(request))
                self.assertFalse(teams.is_discussion_noise_acceptance_item(request))
                self.assertTrue(teams.has_execution_mandate(request))
                self.assertEqual(teams.classify_turn_commitment(request), teams.TURN_COMMITMENT_AUTHORIZED)


class WorkerReplyExtractionTests(unittest.TestCase):
    def setUp(self):
        self.worker_sid = 'worker'
        self.board = SimpleNamespace(lock=Lock(), followups={})
        time_patch = patch.object(team_orchestrator, 'time')
        self.clock = time_patch.start()
        self.addCleanup(time_patch.stop)
        self.clock.monotonic.return_value = 0.0
        transcript_patch = patch.object(team_orchestrator, 'read_raw_host_transcript')
        self.read_transcript = transcript_patch.start()
        self.addCleanup(transcript_patch.stop)

    def extract(self, baseline=0, **kwargs):
        return team_orchestrator._extract_latest_assistant_reply(
            self.board, self.worker_sid, baseline, **kwargs,
        )

    def test_waits_for_final_after_workflow_trigger_and_tools(self):
        messages = [
            {'role': 'assistant', 'phase': 'final_answer', 'text': '上一轮终稿'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '正在核验 Meego'},
            {'role': 'user', 'text': '工作流触发'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '正在调研'},
            {'role': 'assistant', 'phase': 'commentary', 'tool_only': True},
        ]
        final = {'role': 'assistant', 'phase': 'final_answer', 'text': '需求文档已提交'}
        self.read_transcript.side_effect = [
            {'messages': messages},
            {'messages': messages + [final]},
        ]
        self.board.followups[self.worker_sid] = {
            'bridge': SimpleNamespace(latest_agent_text='正在核验 Meego'),
        }
        self.clock.monotonic.side_effect = [0.0, 2.75]

        self.assertEqual(self.extract(baseline=1), '需求文档已提交')
        self.assertEqual(self.read_transcript.call_count, 2)
        self.clock.sleep.assert_called_once_with(0.25)

    def test_returns_tail_final_immediately_and_merges_only_explicit_phases(self):
        for final_phase in ({'phase': 'final_answer'}, {}):
            with self.subTest(final_phase=final_phase):
                self.read_transcript.reset_mock()
                self.read_transcript.return_value = {'messages': [
                    {'role': 'assistant', 'phase': 'final_answer', 'text': '旧回复'},
                    {'role': 'user', 'text': '新请求'},
                    {'role': 'assistant', 'phase': 'final_answer', 'text': '部分结果'},
                    {'role': 'assistant', 'text': ' 完整结果 ', **final_phase},
                    {'role': 'assistant', 'phase': 'final_answer', 'text': ' '},
                ]}

                expected = '部分结果\n\n完整结果' if final_phase else '完整结果'
                self.assertEqual(self.extract(), expected)
                self.read_transcript.assert_called_once_with(self.board, self.worker_sid)
                self.clock.sleep.assert_not_called()

    def test_merges_final_segments_across_background_wakeup(self):
        def final(text):
            return {'role': 'assistant', 'phase': 'final_answer', 'text': text}

        earlier = final('完整排查结论')
        latest = final('后台补查已收尾，与上述结论一致')
        commentary = {'role': 'assistant', 'phase': 'commentary', 'text': '思考过程'}
        messages = [
            final('基线之前的结论'), earlier, commentary, earlier, final('  '),
            final('回测进行中\n<tower-wait>等待回执</tower-wait>'),
            {**final('工具输出'), 'tool_only': True}, latest,
        ]
        self.read_transcript.return_value = {'messages': messages}
        self.assertEqual(self.extract(1, flush_wait=0, final_only=True, with_cursor=True),
                         ('完整排查结论\n\n后台补查已收尾，与上述结论一致', len(messages)))
        self.read_transcript.return_value = {'messages': messages + [commentary]}
        self.assertEqual(self.extract(1, flush_wait=0, final_only=True, with_cursor=True), ('', 1))

    def test_merges_only_after_the_latest_user_or_compaction_boundary(self):
        before = {'role': 'assistant', 'phase': 'final_answer', 'text': '前一轮的结论'}
        after = {'role': 'assistant', 'phase': 'final_answer', 'text': '最新结论'}
        for boundary in (
            {'role': 'user', 'text': '用户追问'},
            {'role': 'system', 'kind': 'compaction', 'text': '上下文已压缩'},
        ):
            with self.subTest(boundary=boundary):
                self.read_transcript.return_value = {'messages': [before, boundary, after]}
                self.assertEqual(self.extract(flush_wait=0, with_cursor=True), ('最新结论', 3))
                self.read_transcript.return_value = {'messages': [before, boundary]}
                self.assertEqual(self.extract(flush_wait=0, with_cursor=True), ('', 0))

    def test_each_boundary_delays_an_earlier_final_until_timeout(self):
        boundaries = [
            {'role': 'user', 'text': '工作流触发'},
            {'role': 'assistant', 'phase': 'commentary', 'text': '正在核验'},
            {'role': 'assistant', 'phase': 'final_answer', 'tool_only': True, 'text': '工具输出'},
            {'role': 'system', 'kind': 'compaction', 'text': '上下文已压缩'},
        ]
        for boundary in boundaries:
            with self.subTest(boundary=boundary):
                self.read_transcript.reset_mock()
                self.clock.sleep.reset_mock()
                self.clock.monotonic.side_effect = [0.0, 0.0, 0.125]
                self.read_transcript.return_value = {'messages': [
                    {'role': 'assistant', 'phase': 'final_answer', 'text': '已有回复'},
                    boundary,
                ]}

                expected = '' if boundary['role'] != 'assistant' else '已有回复'
                self.assertEqual(self.extract(flush_wait=0.125), expected)
                self.assertEqual(self.read_transcript.call_count, 2)
                self.clock.sleep.assert_called_once_with(0.125)

    def test_timeout_falls_back_to_assistant_text_then_bridge_then_empty(self):
        history = {'role': 'assistant', 'phase': 'final_answer', 'text': '上一轮终稿'}
        commentary = {'role': 'assistant', 'phase': 'commentary', 'text': '已核验部分信息'}
        self.board.followups[self.worker_sid] = {
            'bridge': SimpleNamespace(latest_agent_text='进程回复', latest_text='兼容回复'),
        }
        self.read_transcript.return_value = {'messages': [history, commentary]}
        self.assertEqual(self.extract(baseline=1, flush_wait=0), '已核验部分信息')

        self.read_transcript.return_value = {'messages': [history]}
        self.assertEqual(self.extract(baseline=1, flush_wait=0), '进程回复')
        self.board.followups[self.worker_sid]['bridge'].latest_agent_text = ' '
        self.assertEqual(self.extract(baseline=1, flush_wait=0), '兼容回复')
        self.board.followups.clear()
        self.assertEqual(self.extract(baseline=1, flush_wait=0), '')
        self.clock.sleep.assert_not_called()

    def test_wait_directive_is_exclusive_and_hidden_from_display(self):
        tag = '<TOWER-WAIT> SSH 回测\n 输出 </TOWER-WAIT>'
        text = f'正在等待。\n{tag}'
        self.assertEqual(teams.parse_wait_directive(text), 'SSH 回测 输出')
        self.assertEqual(teams.clean_display_reply(text), '正在等待。')
        for invalid in (
            text + '正文', text + tag, '<tower-wait> </tower-wait>',
            '<tower-delegate to="coder">继续</tower-delegate>\n' + text,
            '<tower-verdict status="PASS">通过</tower-verdict>\n' + text,
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(teams.parse_wait_directive(invalid))

    def test_wait_keeps_role_active_through_wakeup_until_final_or_handoff(self):
        for root_sid, final in (
            ('root', '回测完成'),
            (self.worker_sid, '<tower-delegate to="coder">修复回测发现的问题</tower-delegate>'),
        ):
            with self.subTest(root_sid=root_sid, final=final):
                wait_reply = '回测进行中\n<tower-wait>远端回测回执</tower-wait>'
                messages = [{'role': 'assistant', 'phase': 'final_answer', 'text': wait_reply}]
                self.read_transcript.side_effect = lambda *_: {'messages': list(messages)}
                worker = {'status': 'completed', 'worker_status': 'completed'}
                self.board.sessions = {self.worker_sid: worker}
                self.board.followups[self.worker_sid] = {'bridge': SimpleNamespace(latest_agent_text=wait_reply)}
                self.board.bump_event_seq = Mock()
                stop = Event()
                reply = {'role': 'assistant', 'phase': 'final_answer', 'text': final}
                statuses = iter(('commentary', 'running', 'final', 'completed'))

                def poll(_seconds):
                    change = next(statuses)
                    if change == 'commentary':
                        messages.append({'role': 'assistant', 'phase': 'commentary', 'text': '收到宿主心跳'})
                    elif change == 'running':
                        worker.update(status='running', worker_status='running')
                    elif change == 'final':
                        messages.append(reply)
                    else:
                        worker.update(status='completed', worker_status='completed')
                    return False

                with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
                     patch.object(teams, 'update_team_state') as state, \
                     patch.object(stop, 'wait', side_effect=poll) as waited:
                    result = team_orchestrator._await_worker_reply(self.board, root_sid, self.worker_sid, 0, stop)
                self.assertEqual(result, final)
                self.assertEqual(waited.call_count, 4)
                state.assert_called_once_with(root_sid, active_task_brief='等待后台 · 远端回测回执',
                                              active_worker_baseline=1)
                self.board.bump_event_seq.assert_called_once()

    def test_wait_stops_on_cancellation_or_timeout(self):
        self.board.sessions = {}
        self.board.bump_event_seq = Mock()
        self.read_transcript.return_value = {'messages': [
            {'role': 'assistant', 'phase': 'final_answer', 'text': '<tower-wait>回测</tower-wait>'},
        ]}
        stop = Event()
        with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
             patch.object(teams, 'update_team_state'), patch.object(stop, 'wait', side_effect=lambda _: stop.set()):
            with self.assertRaises(InterruptedError):
                team_orchestrator._await_worker_reply(self.board, 'root', self.worker_sid, 0, stop)

        for elapsed, expected in ((1801, '长时间无响应'), (7201, '执行超时')):
            with self.subTest(elapsed=elapsed):
                stop.clear()
                self.clock.monotonic.return_value = 0.0
                idle_timeout = 10_000 if elapsed > 7200 else 1800

                def advance_clock(_seconds):
                    self.clock.monotonic.return_value = elapsed
                    return False

                with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
                     patch.object(team_orchestrator, 'WORKER_IDLE_TIMEOUT', idle_timeout), \
                     patch.object(teams, 'update_team_state'), patch.object(stop, 'wait', side_effect=advance_clock):
                    with self.assertRaisesRegex(RuntimeError, expected):
                        team_orchestrator._await_worker_reply(self.board, 'root', self.worker_sid, 0, stop)

    def test_wait_has_a_bounded_number_of_wakeups(self):
        self.board.sessions = {}
        self.board.bump_event_seq = Mock()
        wait = {'role': 'assistant', 'text': '<tower-wait>仍在回测</tower-wait>'}
        self.read_transcript.side_effect = [{'messages': [wait]}, {'messages': [wait, wait]}]
        with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
             patch.object(team_orchestrator, 'MAX_WORKER_WAITS', 1), patch.object(teams, 'update_team_state'):
            with self.assertRaisesRegex(RuntimeError, '次数已达上限'):
                team_orchestrator._await_worker_reply(self.board, 'root', self.worker_sid, 0, Event())

    def test_supports_async_wait_capability_matrix(self):
        self.assertTrue(teams.supports_async_wait('antigravity', 'app'))
        self.assertTrue(teams.supports_async_wait('antigravity', 'auto'))
        self.assertTrue(teams.supports_async_wait('antigravity', 'auto', antigravity_transport_mode='app'))
        self.assertFalse(teams.supports_async_wait('antigravity', 'cli'))
        self.assertFalse(teams.supports_async_wait('antigravity', 'auto', antigravity_transport_mode='cli'))
        for host in ('codex', 'claude', 'trae', ''):
            for harness in ('cli', 'app', 'auto'):
                with self.subTest(host=host, harness=harness):
                    self.assertFalse(teams.supports_async_wait(host, harness))

    def test_wait_directive_ignored_when_channel_disallows_async_wait(self):
        cases = (
            (
                '构建已运行 21 分钟，仍在下载依赖。\n\n<tower-wait>等待现有镜像构建及后续自动联调回执</tower-wait>',
                '构建已运行 21 分钟，仍在下载依赖。',
                '等待现有镜像构建及后续自动联调回执',
            ),
            (
                '<tower-wait>仅等待远端构建</tower-wait>',
                '',
                '仅等待远端构建',
            ),
        )
        for raw, expected_prose, expected_brief in cases:
            with self.subTest(raw=raw):
                self.board.sessions = {self.worker_sid: {'status': 'completed', 'worker_status': 'completed'}}
                self.board.bump_event_seq = Mock()
                self.read_transcript.return_value = {
                    'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': raw}],
                }
                stop = Event()
                with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
                     patch.object(teams, 'update_team_state') as update_state, \
                     patch.object(stop, 'wait') as waited:
                    result = team_orchestrator._await_worker_reply(
                        self.board, 'root', self.worker_sid, 0, stop, allow_wait=False,
                    )
                waited.assert_not_called()
                update_state.assert_not_called()
                self.board.bump_event_seq.assert_not_called()
                self.assertNotIn('<tower-wait>', result)
                self.assertIsNone(teams.parse_wait_directive(result))
                if expected_prose:
                    self.assertIn(expected_prose, result)
                self.assertIn(expected_brief, result)
                self.assertIn('不支持回合结束后自动异步唤醒', result)

    def test_prompt_and_step_gate_async_wait_by_host_and_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'data'
            workspace = Path(tmp) / 'ws'
            data.mkdir()
            workspace.mkdir()
            cfg = teams.validate_team_config(teams.daily_dev_preset())
            by_id = {r['id']: r for r in cfg['roles']}
            sid = 'team-wait-gate-root'
            with patch.object(paths, 'DATA_DIR', data):
                teams._invalidate_cache()
                teams.enable_team_session(sid, cfg, data_dir=data)

                p_lead_app, _ = teams.build_worker_prompt_with_delta(
                    sid, cfg, by_id['lead'], '推进任务', harness='app', is_coordinator=True, data_dir=data,
                )
                self.assertIn('后台等待协议', p_lead_app)
                self.assertNotIn('严禁输出 `<tower-wait>`', p_lead_app)

                p_lead_cli, _ = teams.build_worker_prompt_with_delta(
                    sid, cfg, by_id['lead'], '推进任务', harness='cli', is_coordinator=True, data_dir=data,
                )
                self.assertNotIn('后台等待协议', p_lead_cli)
                self.assertIn('严禁输出 `<tower-wait>`', p_lead_cli)

                p_ops_codex, _ = teams.build_worker_prompt_with_delta(
                    sid, cfg, by_id['ops'], '构建镜像', harness='cli', is_coordinator=False, data_dir=data,
                )
                self.assertNotIn('后台等待协议', p_ops_codex)
                self.assertIn('严禁输出 `<tower-wait>`', p_ops_codex)

                claude_role = dict(by_id['coder'], host='claude', harness='cli')
                p_claude, _ = teams.build_worker_prompt_with_delta(
                    sid, cfg, claude_role, '写代码', harness='cli', is_coordinator=False, data_dir=data,
                )
                self.assertNotIn('后台等待协议', p_claude)
                self.assertIn('严禁输出 `<tower-wait>`', p_claude)

                # End-to-end `_execute_role_step` for a Codex worker returning `<tower-wait>` must settle immediately.
                worker_sid = 'codex-ops-worker'
                self.board.sessions = {
                    sid: {'cwd': str(workspace), 'provider': 'antigravity', 'status': 'running'},
                    worker_sid: {'cwd': str(workspace), 'provider': 'codex', 'status': 'completed'},
                }
                self.board.followups = {}
                self.board.bump_event_seq = Mock()
                wait_reply = 'ipsw 编译完成，仍在下载依赖。\n<tower-wait>等待远端构建完成</tower-wait>'
                self.read_transcript.return_value = {
                    'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': wait_reply}],
                }
                captured_prompts = []

                def fake_codex_launcher(_board, _root, _role, _cwd, full_prompt, *_args, **_kw):
                    captured_prompts.append(full_prompt)
                    return worker_sid, 0, 'cli'

                with patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False), \
                     patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
                     patch.object(team_orchestrator, '_launch_or_resume_codex_worker', side_effect=fake_codex_launcher):
                    result = team_orchestrator._execute_role_step(
                        self.board, sid, cfg, by_id['ops'], '核查构建', stop_event=Event(),
                    )
                teams._invalidate_cache()

            self.assertEqual(len(captured_prompts), 1)
            self.assertNotIn('后台等待协议', captured_prompts[0])
            self.assertIn('严禁输出 `<tower-wait>`', captured_prompts[0])
            self.assertIn('ipsw 编译完成', result['clean_reply'])
            self.assertIn('等待远端构建完成', result['clean_reply'])
            self.assertIn('不支持回合结束后自动异步唤醒', result['clean_reply'])
            self.assertNotIn('<tower-wait>', result['raw_reply'])

    def test_reused_antigravity_cli_worker_disables_async_wait(self):
        cfg = teams.validate_team_config(teams.daily_dev_preset())
        lead = next(role for role in cfg['roles'] if role['id'] == 'lead')
        sid = 'team-reused-cli-root'
        worker_sid = self.worker_sid
        final = {
            'role': 'assistant', 'phase': 'final_answer',
            'text': '构建仍在下载依赖。\n<tower-wait>等待构建完成</tower-wait>',
        }
        for harness in ('app', 'auto'):
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp) / 'data'
                workspace = Path(tmp) / 'ws'
                workspace.mkdir()
                self.board.sessions = {
                    sid: {'cwd': str(workspace), 'provider': 'antigravity', 'status': 'running'},
                    worker_sid: {'endpoint': 'antigravity_cli', 'status': 'completed'},
                }
                self.board.followups = {}
                self.board.bump_event_seq = Mock()
                self.read_transcript.side_effect = [{'messages': []}, {'messages': [final]}]

                def complete_cli_followup(*args, **kwargs):
                    self.board.sessions[worker_sid]['worker_status'] = 'completed'

                stop = Event()
                with (
                    patch.object(paths, 'DATA_DIR', data),
                    patch.object(team_orchestrator, 'get_antigravity_transport_mode', return_value='app'),
                    patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, '', {})),
                    patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value=None),
                    patch.object(team_orchestrator, 'schedule_hide_background_conversation'),
                    patch.object(team_orchestrator, '_should_call_archive_bridge', return_value=False),
                    patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False),
                    patch.object(team_orchestrator, 'launch_antigravity_followup', side_effect=complete_cli_followup) as launch,
                    patch.object(stop, 'wait', side_effect=AssertionError('CLI worker must not wait for a wakeup')) as waited,
                ):
                    teams.enable_team_session(sid, cfg, data_dir=data)
                    teams.bind_worker_session(sid, lead['id'], worker_sid, 'antigravity', data_dir=data)
                    result = team_orchestrator._execute_role_step(
                        self.board, sid, cfg, dict(lead, harness=harness), '核查构建',
                        allow_delegation=True, stop_event=stop,
                    )

                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[1], worker_sid)
                prompt = launch.call_args.kwargs['prompt']
                self.assertNotIn('后台等待协议', prompt)
                self.assertIn('严禁输出 `<tower-wait>`', prompt)
                self.assertEqual(result['actual_harness'], 'cli')
                self.assertIn('构建仍在下载依赖。', result['raw_reply'])
                self.assertIn('等待构建完成', result['raw_reply'])
                self.assertIn('不支持回合结束后自动异步唤醒', result['raw_reply'])
                self.assertNotIn('<tower-wait>', result['raw_reply'])
                waited.assert_not_called()


class MultiAgentTeamsTests(unittest.TestCase):
    def setUp(self):
        self.initial_threads = set(enumerate_threads())
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        # Existing orchestration tests exercise fake workers without making real model calls.
        self.patches = [
            # Exercise the real catch-up and gate using a local response with no new goals.
            patch.object(goal_ledger, 'catch_up_sync', wraps=partial(
                goal_ledger.catch_up_sync,
                distiller=lambda _: {'north_stars': [], 'constraints': [], 'subtasks': []},
            )),
            patch.object(final_gate, 'evaluate', return_value={
                'verdict': 'PASS', 'summary': '测试替身裁决', 'hard_issues': [], 'advisory_notes': [],
            }),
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
        # Keep the test data patches active until this test's orchestration exits.
        for thread in enumerate_threads():
            if thread not in self.initial_threads and thread.name.startswith('team-orch-'):
                thread.join(timeout=3.0)
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_native_readiness_uses_real_host_entry_points(self):
        self.assertIs(team_orchestrator.relay_health, app_native_bridge.relay_health)
        self.assertIs(team_orchestrator.direct_bridge_available, agy_app.direct_bridge_available)
        for host in ('codex', 'antigravity'):
            ready, status, detail = team_orchestrator.check_native_harness_ready(self.board, host)
            self.assertIsInstance(ready, bool)
            self.assertIsInstance(status, str)
            self.assertIsInstance(detail, dict)
        with patch.object(team_orchestrator, 'relay_health', return_value={'status': 'ready', 'app_connected': False}):
            self.assertFalse(team_orchestrator.check_native_harness_ready(self.board, 'codex')[0])
        with patch.object(team_orchestrator, 'relay_health', return_value={'status': 'ready', 'app_connected': True}):
            self.assertTrue(team_orchestrator.check_native_harness_ready(self.board, 'codex')[0])

    def test_team_question_list_detail_and_answer_share_the_active_worker_order(self):
        root_sid = '54d5a92f-a07d-48b0-8c61-73c79f4519ec'
        agy_sid, codex_sid = 'agy-question-worker', 'codex-question-worker'
        teams.enable_team_session(root_sid, teams.daily_dev_preset(), virtual_root=True)
        teams.bind_worker_session(root_sid, 'lead', agy_sid, 'antigravity', agy_sid)
        teams.bind_worker_session(root_sid, 'coder', codex_sid, 'codex', codex_sid)
        teams.update_team_state(root_sid, status='running', active_worker_sid=agy_sid, active_roles=[
            {'role_id': 'coder', 'worker_sid': codex_sid},
            {'role_id': 'lead', 'worker_sid': agy_sid},
        ])
        for sid, provider in ((root_sid, 'codex'), (agy_sid, 'antigravity'), (codex_sid, 'codex')):
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': provider, 'status': 'running', 'updated_at': 1,
                'created_by_board': True,
            }
        question = {'id': 'q0', 'question': '是否继续？', 'options': [{'label': '继续', 'description': ''}]}
        agy_waits = routes.antigravity_waits(self.board)
        agy_ticket = agy_waits.open(agy_sid, 'question', 60, {'questions': [question]})
        self.board.antigravity_transcripts[agy_sid] = self.root / 'transcript.jsonl'
        bridge = Mock(spec=app_native_bridge.AppServerBridge)
        bridge.pending_questions.return_value = [
            {'id': 'bridge', 'kind': 'blocking', 'turn_id': 'codex-turn', 'questions': [question]},
        ]
        self.board.followups[codex_sid] = {'bridge': bridge}
        handler = object.__new__(web_handler.Handler)
        handler.server = self.board
        handler.current_principal = Mock(return_value=SimpleNamespace(kind='browser', authenticated=True, is_local=True))
        handler.from_local_browser = Mock(return_value=False)
        handler.send_json = Mock()
        handler.handle_question_answer = Mock()
        match = Mock()
        match.group.return_value = root_sid

        def assert_question(worker_sid, ticket_id, *, desktop=False, deadline=None):
            routes.get_sessions(handler, '/api/sessions', None)
            status, payload = handler.send_json.call_args.args
            self.assertEqual(status, 200)
            row, = [item for item in payload['sessions'] if item['session_id'] == root_sid]
            self.assertEqual(row['awaiting'], 'question')
            self.assertTrue(row['needs_input'])
            self.assertEqual(row['awaiting_ticket'], ticket_id)
            self.assertEqual(row.get('awaiting_deadline'), deadline)
            self.assertIs(bool(row.get('desktop_awaiting_question')), desktop)
            routes.get_questions(handler, '', match)
            status, data = handler.send_json.call_args.args
            self.assertEqual(status, 200)
            self.assertEqual(row['pending_questions'], data['pending'])
            self.assertIs(row['questions_connected'], data['connected'])
            routes.post_questions(handler, '', match)
            handler.handle_question_answer.assert_called_with(worker_sid)
            return data['pending'][0]

        self.assertEqual(teams.question_session_id(root_sid), agy_sid)
        with patch.object(routes, '_installed_hosts_map', return_value={}), \
                patch.object(routes.antigravity_sessions, 'pending_desktop_question') as desktop, \
                patch.object(routes.antigravity_launch, 'resolve_agy', return_value=None):
            desktop.return_value = {'step_index': 3, 'questions': [question]}
            assert_question(agy_sid, agy_ticket['id'], deadline=agy_ticket['deadline'])
            desktop.assert_not_called()
            agy_waits.close(agy_ticket['id'])
            group = assert_question(agy_sid, f'desktop-3:{agy_sid}', desktop=True)
            self.assertEqual(group['turn_id'], group['id'])
            self.assertTrue(group['desktop_only'])
            self.assertFalse(group['can_continue_from_board'])

            desktop.return_value = None
            assert_question(codex_sid, 'bridge')
            bridge.pending_questions.return_value = []
            native_group = {'id': 'native', 'kind': 'async', 'turn_id': 'native-turn', 'questions': [question]}
            native_questions = {'connected': True, 'pending': [native_group]}
            self.board.questions.cache[codex_sid] = (time.monotonic(), native_questions)
            with patch.object(self.board.questions, 'get', return_value=native_questions) as native:
                assert_question(codex_sid, 'native')
                self.assertEqual([call.args for call in native.call_args_list], [(codex_sid,)] * 3)

    def test_team_empty_questions_are_stale_without_native_ipc(self):
        root_sid, worker_sid = 'empty-team-root', 'idle-codex-worker'
        teams.enable_team_session(root_sid, teams.daily_dev_preset(), virtual_root=True)
        teams.bind_worker_session(root_sid, 'coder', worker_sid, 'codex', worker_sid)
        self.board.sessions[root_sid] = {'provider': 'codex', 'is_team_root': True}
        self.board.sessions[worker_sid] = {'provider': 'codex', 'is_team_worker': True, 'endpoint': 'codex_cli'}
        handler = object.__new__(web_handler.Handler)
        handler.server = self.board
        handler.current_principal = Mock(return_value=SimpleNamespace(kind='browser'))
        handler.send_json = Mock()
        handler.handle_question_answer = Mock()
        match = Mock()
        match.group.return_value = root_sid
        with patch.object(self.board.questions, 'get') as get, patch.object(self.board.questions, 'answer') as answer:
            for active in (None, worker_sid):
                with self.subTest(active=active):
                    teams.update_team_state(root_sid, active_worker_sid=active)
                    routes.post_questions(handler, '', match)
                    status, body = handler.send_json.call_args.args
                    self.assertEqual(status, 409)
                    self.assertIs(body.get('stale'), True)
                    handler.handle_question_answer.assert_not_called()
            get.assert_not_called()
            answer.assert_not_called()

    def test_virtual_team_root_direct_answer_is_stale(self):
        sid = 'virtual-team-root-answer'
        teams.enable_team_session(sid, teams.daily_dev_preset(), virtual_root=True)
        self.board.sessions[sid] = {'provider': 'codex'}
        handler = object.__new__(web_handler.Handler)
        handler.server = self.board
        handler.read_browser_json = Mock(return_value={'answers': {'q0': '继续'}})
        handler.send_json = Mock()
        with patch.object(self.board.questions, 'get') as get, patch.object(self.board.questions, 'answer') as answer:
            handler.handle_question_answer(sid)
            self.assertEqual(handler.send_json.call_args.args[0], 409)
            self.assertIs(handler.send_json.call_args.args[1].get('stale'), True)
            get.assert_not_called()
            answer.assert_not_called()
        handler.read_browser_json.assert_called_once_with(32768)

    def test_unregistered_antigravity_answer_uses_actual_provider(self):
        sid = 'unregistered-antigravity-answer'
        self.board.sessions[sid] = {'provider': 'antigravity'}
        handler = object.__new__(web_handler.Handler)
        handler.server = self.board
        handler.read_browser_json = Mock(return_value={'question_id': 'closed', 'answers': {'q0': '继续'}})
        handler.send_json = Mock()
        handler.handle_antigravity_answer = Mock(wraps=handler.handle_antigravity_answer)
        with patch.object(self.board.questions, 'answer') as answer:
            handler.handle_question_answer(sid)
            handler.handle_antigravity_answer.assert_called_once_with(sid)
            self.assertEqual(handler.send_json.call_args.args[0], 409)
            self.assertIs(handler.send_json.call_args.args[1].get('stale'), True)
            answer.assert_not_called()

    def test_team_native_probe_preserves_pending_and_disconnection(self):
        root_sid, worker_sid = 'native-probe-root', 'native-desktop-worker'
        teams.enable_team_session(root_sid, teams.daily_dev_preset(), virtual_root=True)
        teams.bind_worker_session(root_sid, 'coder', worker_sid, 'codex', worker_sid)
        teams.update_team_state(root_sid, active_worker_sid=worker_sid)
        self.board.sessions[root_sid] = {'provider': 'codex', 'is_team_root': True}
        self.board.sessions[worker_sid] = {'provider': 'codex'}
        handler = object.__new__(web_handler.Handler)
        handler.server = self.board
        handler.current_principal = Mock(return_value=SimpleNamespace(kind='browser'))
        handler.send_json = Mock()
        handler.handle_question_answer = Mock()
        match = Mock()
        match.group.return_value = root_sid
        for result in ({'connected': True, 'pending': [{'id': 'native'}]},
                       {'connected': False, 'pending': []}, {'connected': True, 'pending': []}):
            with self.subTest(result=result), patch.object(self.board.questions, 'get', return_value=result) as get:
                handler.handle_question_answer.reset_mock()
                routes.post_questions(handler, '', match)
                get.assert_called_once_with(worker_sid)
                if result['pending'] or not result['connected']:
                    handler.handle_question_answer.assert_called_once_with(worker_sid)
                else:
                    handler.handle_question_answer.assert_not_called()
                    self.assertIs(handler.send_json.call_args.args[1].get('stale'), True)
        handler.headers = {}
        handler.valid_write_origin = Mock(return_value=False)
        with patch.object(self.board.questions, 'get', return_value={'connected': True, 'pending': []}):
            routes.post_questions(handler, '', match)
        self.assertEqual(handler.send_json.call_args.args[0], 403)

    def test_delegation_specs_respect_markdown_and_scope(self):
        roles = teams.active_roles(teams.daily_dev_preset())
        example = '<tower-delegate to="example"><tower-spec>样例</tower-spec></tower-delegate>'
        code = f'`{example}`\n\n> ~~~xml\n> {example}\n> ~~~'
        brief = '修复解析器\n```xml\n</tower-spec></tower-delegate>\n```\n保留示例中的标签'
        delegation = f'<tower-delegate to="coder"><tower-spec>{brief}</tower-spec></tower-delegate>'
        for outer, expected in (('', brief), ('<tower-spec>独立方案</tower-spec>\n', '独立方案')):
            with self.subTest(outer=outer):
                raw = f'{outer}{code}\n\n{delegation}'
                spec, stripped = teams.extract_and_strip_spec(raw)
                self.assertEqual(spec, expected)
                self.assertEqual(stripped, f'{code}\n\n<tower-delegate to="coder">{brief}</tower-delegate>')
                for reply in (raw, stripped):
                    orders, failures = teams.parse_delegations_with_diagnostics(reply, roles)
                    self.assertEqual([(target['id'], text) for target, text, *_ in orders], [('coder', brief)])
                    self.assertEqual(failures, [])
        self.assertEqual(teams.extract_and_strip_spec(code), ('', code))
        self.assertEqual(teams.parse_delegations_with_diagnostics(code, roles), ([], []))

    def test_delegation_diagnostics_list_every_failed_opening(self):
        roles = teams.active_roles(teams.daily_dev_preset())
        raw = '\n'.join((
            '<tower-delegate to="coder">缺少闭合标签',
            '<tower-delegate to="missing">指派给未知角色</tower-delegate>',
            '<tower-delegate to="coder">  </tower-delegate>',
            '<tower-delegate to="coder" to="ops">重复角色</tower-delegate>',
            '<tower-delegate to="coder" fallback>属性缺值</tower-delegate>',
            '<tower-delegate="coder">属性缺少键名</tower-delegate>',
            '<tower-delegate to="coder">正常工单</tower-delegate>',
            '<tower-delegate to="coder"',
        ))
        orders, failures = teams.parse_delegations_with_diagnostics(raw, roles)
        self.assertEqual([(target['id'], brief) for target, brief, *_ in orders], [('coder', '正常工单')])
        self.assertEqual([(item['line'], item['code']) for item in failures], [
            (1, 'unclosed_tag'), (2, 'invalid_role'), (3, 'empty_brief'),
            (4, 'duplicate_attribute'), (5, 'malformed_attributes'), (6, 'malformed_attributes'), (8, 'unclosed_tag'),
        ])

    def test_invalid_delegations_correct_twice_then_pause_and_resume(self):
        sid = 'delegation-parse-error'
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace)}
        teams.enable_team_session(sid, teams.daily_dev_preset())
        malformed = (
            '已开工。\n<tower-spec>修复派单</tower-spec>\n'
            '<tower-delegate to="coder">缺少闭合标签\n'
            '<tower-delegate to="missing">未知角色</tower-delegate>\n'
            '<tower-delegate to="coder">  </tower-delegate>'
        )
        worker = Mock(side_effect=[(malformed, None), (malformed, None), ('已经开始处理。', None)])
        with patch.object(team_orchestrator.proposal_review, 'should_review_proposal') as proposal, \
             patch.object(team_orchestrator, '_audit_closing_reply') as gate:
            team_orchestrator.start_team_turn(self.board, sid, prompt='修复派单解析', worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
            proposal.assert_not_called()
            gate.assert_not_called()
        self.assertEqual(worker.call_count, 3)
        for call in worker.call_args_list[1:]:
            self.assertIn('3 条派单解析失败', call.args[2])
            self.assertIn('@missing', call.args[2])
        state = teams.get_team_session(sid)['state']
        cp = state['checkpoint']
        self.assertEqual(state['status'], 'paused_checkpoint')
        self.assertEqual(cp['kind'], 'delegation_parse_error')
        self.assertEqual(cp['delegation_parse_rejects'], 2)
        self.assertEqual([d['code'] for d in cp['parse_diagnostics']], ['unclosed_tag', 'invalid_role', 'empty_brief'])
        entries = teams.list_ledger_entries(sid)
        self.assertEqual(sum(e['meta'].get('kind') == 'delegation_parse_rejected' for e in entries), 3)
        self.assertFalse(any(e['entry_kind'] in {'handoff', 'role_reply'} for e in entries))

        repaired = Mock(side_effect=[
            ('<tower-delegate to="coder"><tower-spec>修复派单</tower-spec></tower-delegate>', None),
            ('修复并验证完成。', None), ('已完成修复。', None),
        ])
        team_orchestrator.start_team_turn(self.board, sid, prompt='', resume_checkpoint=True, worker_executor=repaired)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual([call.args[0]['id'] for call in repaired.call_args_list], ['lead', 'coder', 'lead'])
        self.assertIn('重新下发', repaired.call_args_list[0].args[2])
        self.assertIn('修复派单', repaired.call_args_list[1].args[2])
        state = teams.get_team_session(sid)['state']
        self.assertEqual(state['status'], 'idle')
        self.assertIsNone(state['checkpoint'])

    def test_partial_delegation_failure_is_reported_with_batch_feedback(self):
        sid = 'delegation-parse-partial'
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace)}
        teams.enable_team_session(sid, teams.daily_dev_preset())
        worker = Mock(side_effect=[
            ('<tower-delegate to="coder">执行修改</tower-delegate>\n'
             '<tower-delegate to="missing">复核修改</tower-delegate>', None),
            ('修改完成。', None), ('修改完成，复核尚未执行。', None),
        ])
        team_orchestrator.start_team_turn(self.board, sid, prompt='修复派单解析', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual([call.args[0]['id'] for call in worker.call_args_list], ['lead', 'coder', 'lead'])
        self.assertIn('1 条派单解析失败', worker.call_args_list[-1].args[2])
        self.assertIn('修改完成', worker.call_args_list[-1].args[2])
        warnings = [e for e in teams.list_ledger_entries(sid) if e['meta'].get('kind') == 'delegation_parse_warning']
        self.assertEqual(len(warnings), 1)
        self.assertIn('@missing', warnings[0]['text'])

    def test_delegation_parse_error_pauses_at_the_turn_budget(self):
        sid = 'delegation-parse-budget'
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace)}
        teams.enable_team_session(sid, dict(teams.daily_dev_preset(), max_hops=1))
        worker = Mock(return_value=('<tower-delegate to="coder">工单缺少闭合标签', None))
        team_orchestrator.start_team_turn(self.board, sid, prompt='修复派单解析', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual(worker.call_count, 2)
        state = teams.get_team_session(sid)['state']
        self.assertEqual(state['status'], 'paused_checkpoint')
        self.assertEqual(state['checkpoint']['kind'], 'delegation_parse_error')
        self.assertEqual(state['checkpoint']['delegation_parse_rejects'], 1)
        self.assertIn('预算已用尽', state['checkpoint']['reason'])

    def test_per_delegation_cli_authorization_and_notice(self):
        sid = '54d5a92f-a07d-48b0-8c61-73c79f4519ec'
        cfg = teams.daily_dev_preset()
        teams.enable_team_session(sid, cfg)
        roles = teams.active_roles(cfg)
        operator = next(r for r in roles if r['mention'] == 'operator')
        cases = (
            ('to="operator"', False),
            ('fallback=\'cli\' to="operator"', True),
            ('to=\'operator\' fallback="cli"', True),
            ('to="operator" fallback="auto"', False),
        )
        for attrs, permitted in cases:
            with self.subTest(attrs=attrs):
                text = f'<tower-delegate {attrs}>无头验收</tower-delegate>'
                self.assertEqual(teams.parse_delegations(text, roles), [(operator, '无头验收', permitted, None)])
                self.assertEqual(teams.clean_display_reply(text), '')
        self.assertEqual(teams.parse_delegations('<tower-delegate to="operator" fallback="cli" fallback="cli">任务</tower-delegate>', roles), [])
        for effort in teams.VALID_DELEGATE_EFFORTS:
            self.assertEqual(
                teams.parse_delegations(f'<tower-delegate to="operator" fallback="cli" effort=" {effort.upper()} ">任务</tower-delegate>', roles),
                [(operator, '任务', True, effort)],
            )
        self.assertEqual(
            teams.parse_delegations('<tower-delegate to="operator" effort="invalid">任务</tower-delegate>', roles),
            [(operator, '任务', False, None)],
        )

        lead = next(r for r in roles if r['mention'] == cfg['coordinator_role'])
        for connected, expected in ((True, 'app'), (False, 'cli')):
            with self.subTest(connected=connected):
                # The actual dynamic runner consumes the tag, selects a harness and saves the reply.
                replies = iter((
                    '<tower-delegate fallback="cli" to="operator">无头验收</tower-delegate>',
                    '验收完成',
                    '已汇总',
                ))
                with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(connected, 'test', {})), \
                     patch.object(team_orchestrator, 'resolve_codex_cli', return_value='/test/codex'):
                    result = team_orchestrator._run_dynamic_flow(
                        self.board, sid, cfg, lead, '检查页面',
                        worker_executor=lambda *_: (next(replies), None),
                    )
                self.assertEqual(result, 'completed')
                meta = next(e['meta'] for e in reversed(teams.list_ledger_entries(sid))
                            if e['entry_kind'] == 'role_reply' and e['role_id'] == operator['id'])
                self.assertEqual(meta['actual_harness'], expected)
                self.assertEqual(meta.get('harness_notice'), None if connected else team_orchestrator.CLI_FALLBACK_NOTICE)

    def test_step_effort_override_uses_host_capabilities_and_copies_role(self):
        apply = team_orchestrator.apply_step_effort_override
        cases = (
            ('codex', 'gpt-6.2-sol', 'high', 'minimal', 'gpt-6.2-sol', 'minimal'),
            ('claude', 'opus', 'high', 'medium', 'opus', 'medium'),
            ('claude', 'opus', 'high', 'minimal', 'opus', 'high'),
            ('claude', 'incompatible-model', 'high', 'medium', 'incompatible-model', 'high'),
            ('antigravity', 'gemini-4-neon-high', 'high', 'medium', 'gemini-4-neon-medium', 'medium'),
            ('antigravity', 'gemini-4-carbon-medium', 'medium', 'xhigh', 'gemini-4-carbon-medium', 'medium'),
            ('antigravity', 'gemini-4-argon-high', 'high', 'medium', 'gemini-4-argon-high', 'high'),
            ('antigravity', 'gemini-4-argon-high', '', 'high', 'gemini-4-argon-high', ''),
            ('antigravity', 'gemini-custom-high', 'high', 'medium', 'gemini-custom-high', 'high'),
            ('antigravity', '', '', 'low', '', ''),
        )
        for host, model, effort, requested, effective_model, effective_effort in cases:
            with self.subTest(host=host, model=model, requested=requested):
                role = dict(host=host, model=model, effort=effort)
                resolved = apply(role, requested)
                self.assertIsNot(resolved, role)
                self.assertEqual(resolved, dict(role, model=effective_model, effort=effective_effort))
                self.assertEqual(role, dict(host=host, model=model, effort=effort))
                self.assertEqual(apply(role, 'unsupported'), role)
        self.assertEqual(
            team_orchestrator.compose_agy_model_effort('gemini-4-carbon-medium', 'xhigh'),
            ('gemini-4-carbon-medium', 'medium'),
        )

    def test_dynamic_orders_record_resolved_effort_and_keep_config_json(self):
        sid = 'dynamic-effort-metadata'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        for role in cfg['roles']:
            if role['id'] == 'ops':
                role.update(host='claude', model='opus', effort='high')
        self.board.sessions[sid] = {'session_id': sid, 'cwd': str(self.workspace), 'provider': 'antigravity'}
        teams.enable_team_session(sid, cfg)
        planned_model = 'gpt-6.2-sol'

        def read_config():
            with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
                return db.execute("SELECT config_json FROM team_sessions WHERE root_session_id=?", (sid,)).fetchone()[0]

        original = read_config()
        instructions = (
            ('coder', 'medium', planned_model, 'medium'),
            ('coder', 'max', planned_model, 'high'),
            ('ops', 'medium', 'opus', 'medium'),
            ('ops', 'minimal', 'opus', 'high'),
            ('reviewer', 'medium', 'gemini-4-neon-medium', 'medium'),
            ('coder', None, planned_model, 'high'),
        )
        dispatch = '\n'.join(
            f'<tower-delegate to="{target}" slice="task-{index}"' + (f' effort="{effort}"' if effort else '')
            + f'>执行独立任务 {index}</tower-delegate>'
            for index, (target, effort, *_) in enumerate(instructions, 1)
        )
        actual = []

        def worker(role, full_prompt, instruction):
            if role['id'] == 'lead':
                return (dispatch if not actual else '已汇总回执', None)
            actual.append((role['id'], role['model'], role['effort']))
            return ('任务回执', None)

        with patch.object(self.board, 'available_models', return_value=[
            {'id': planned_model, 'efforts': ['medium', 'high'], 'default_effort': 'high'},
        ]):
            team_orchestrator.start_team_turn(self.board, sid, prompt='执行派单', worker_executor=worker)
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        expected_actual = [(role, model, effort) for role, _, model, effort in instructions]
        # Steps 3 (`ops`) and 4 (`reviewer`) are adjacent non-write distinct roles and run concurrently.
        self.assertEqual(actual[:3], expected_actual[:3])
        self.assertCountEqual(actual[3:5], expected_actual[3:5])
        self.assertEqual(actual[5:], expected_actual[5:],
                         [(entry['entry_kind'], entry['text']) for entry in teams.list_ledger_entries(sid)])
        self.assertEqual(read_config(), original)
        entries = teams.list_ledger_entries(sid)
        handoffs = [e['meta'] for e in entries if e['entry_kind'] == 'handoff' and e['meta'].get('to_mention') != 'lead']
        replies = [e for e in entries if e['entry_kind'] == 'role_reply' and e['role_id'] != 'lead']
        self.assertCountEqual([
            (meta['to_mention'], meta['effort_override'], meta['effective_model'], meta['effective_effort'])
            for meta in handoffs
        ], instructions)
        self.assertCountEqual([
            (e['role_id'], e['meta'].get('effort_override'), e['meta']['model'], e['meta']['effective_effort'])
            for e in replies
        ], instructions)

    def test_antigravity_native_model_restored_after_interrupted_reply_or_cli_turn(self):
        import antigravity_app_sidecar as sidecar_worker

        sid, worker_sid = 'native-team-effort', 'native-reviewer-effort'
        cfg = teams.daily_dev_preset()
        reviewer = next(r for r in cfg['roles'] if r['id'] == 'reviewer')
        reviewer['harness'] = 'app'
        reviewer['session_policy'] = 'reuse'
        self.board.sessions[sid] = {'session_id': sid, 'cwd': str(self.workspace), 'provider': 'antigravity'}
        self.board.sessions[worker_sid] = {
            'session_id': worker_sid, 'cwd': str(self.workspace), 'provider': 'antigravity',
            'native_session_id': worker_sid, 'endpoint': 'antigravity_app',
        }
        teams.enable_team_session(sid, cfg)
        teams.bind_worker_session(sid, reviewer['id'], worker_sid, 'antigravity', worker_sid)
        sidecar = team_orchestrator.antigravity_sidecar(self.board)
        updated_role = team_orchestrator.apply_step_effort_override(reviewer, 'medium')

        def run_step(role, **kwargs):
            return team_orchestrator._execute_role_step(self.board, sid, cfg, role, '核验工作区', **kwargs)

        seen = []

        def acknowledge_app_delivery(board, _sid, _worker_sid, _baseline, _stop_event):
            job = sidecar.poll(worker_id='test-sidecar', supports_send_model=True, wait_seconds=0)
            self.assertEqual(job['native_session_id'], worker_sid)

            def fake_run(command, **_):
                seen.append(command)
                return SimpleNamespace(returncode=0, stdout='sent', stderr='')

            result = sidecar_worker.execute_job(job, ['agentapi'], True, run=fake_run)
            self.assertTrue(result['ok'])
            handler = SimpleNamespace(server=board, read_plugin_json=Mock(return_value=result), send_json=Mock())
            web_handler.Handler.handle_antigravity_sidecar_complete(handler)
            handler.send_json.assert_called_once_with(200, {'ok': True})
            self.assertEqual(teams.get_team_session(sid)['workers'][reviewer['id']]['app_model'], job['model'])
            return '已核验'

        with patch.object(team_orchestrator, '_probe_local_control_plane_ready', return_value=True), \
             patch.object(team_orchestrator, '_preserve_warm_session_effort',
                          side_effect=lambda _b, _s, r, opts, _w, **kw: (r, opts, None)), \
             patch.object(team_orchestrator, 'direct_bridge_available', return_value=True), \
             patch.object(agy_app, 'direct_bridge_available', return_value=True), \
             patch.object(sidecar, 'is_connected', return_value=False) as connected, \
             patch.object(team_orchestrator, 'schedule_hide_background_conversation'), \
             patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': []}), \
             patch.object(team_orchestrator, '_await_worker_reply') as wait_reply, \
             patch.object(team_orchestrator, 'launch_antigravity_followup') as cli_launch, \
             patch.object(team_orchestrator, '_notify_role_delegation'):
            # Non-root worker with direct_bridge online rotates to a fresh hidden sub-session on the
            # requested model instead of pausing on missing external sidecar.
            rotated_sid = '22222222-2222-4222-8222-222222222222'
            with patch.object(
                team_orchestrator,
                'run_direct_agentapi_job',
                return_value={'ok': True, 'conversation_id': rotated_sid, 'stdout': rotated_sid, 'stderr': ''},
            ) as direct_new, patch.object(
                team_orchestrator,
                '_bind_antigravity_app_launch',
                return_value=rotated_sid,
            ):
                wait_reply.return_value = '已通过直连新子会话核验'
                run_step(updated_role, effort_override='medium')
            self.assertEqual(direct_new.call_args.args[0]['kind'], 'new_conversation')
            self.assertEqual(direct_new.call_args.args[0]['model'], updated_role['model'])
            self.assertEqual(teams.get_team_session(sid)['workers'][reviewer['id']]['worker_session_id'], rotated_sid)
            self.assertEqual(teams.get_team_session(sid)['workers'][reviewer['id']]['app_model'], updated_role['model'])
            self.assertFalse(sidecar.pending_order)
            # checkpoint_sidecar_missing must allow non-root worker resume via direct_bridge,
            # while still requiring sidecar for root-session checkpoints.
            self.assertFalse(team_orchestrator.checkpoint_sidecar_missing(
                sid,
                {'requires_sidecar': True, 'blocked_host': 'antigravity', 'blocked_role_id': reviewer['id']},
                {'direct': True, 'sidecar': False},
            ))
            teams.bind_worker_session(sid, 'lead', sid, 'antigravity', sid)
            self.assertTrue(team_orchestrator.checkpoint_sidecar_missing(
                sid,
                {'requires_sidecar': True, 'blocked_host': 'antigravity', 'blocked_role_id': 'lead'},
                {'direct': True, 'sidecar': False},
            ))

            # Re-bind back to original worker_sid to verify sidecar-connected delivery & model restore.
            teams.bind_worker_session(sid, reviewer['id'], worker_sid, 'antigravity', worker_sid)
            connected.return_value = True
            sidecar.poll(worker_id='test-sidecar', supports_send_model=True, wait_seconds=0)

            def interrupt_after_delivery(*args):
                acknowledge_app_delivery(*args)
                raise InterruptedError('投递确认后用户停止')

            wait_reply.side_effect = interrupt_after_delivery
            with self.assertRaisesRegex(InterruptedError, '投递确认后用户停止'):
                run_step(updated_role, effort_override='medium')
            self.assertEqual(len(teams.list_ledger_entries(sid)), 1)

            wait_reply.side_effect = acknowledge_app_delivery
            run_step(reviewer)
            run_step(updated_role, effort_override='medium')

            wait_reply.side_effect = None
            wait_reply.return_value = 'CLI 已核验'
            run_step(reviewer, harness_override='cli')
            cli_launch.assert_called_once()
            self.assertEqual(teams.list_ledger_entries(sid)[-1]['meta']['actual_harness'], 'cli')
            self.assertEqual(teams.get_team_session(sid)['workers'][reviewer['id']]['app_model'], updated_role['model'])

            wait_reply.side_effect = acknowledge_app_delivery
            run_step(reviewer)
            self.assertEqual([cmd[:5] for cmd in seen], [
                ['agentapi', 'send-message', '--as-user', f'--model={model}', worker_sid]
                for model in [updated_role['model'], reviewer['model']] * 2
            ])

    def test_antigravity_app_new_session_records_model_before_waiting_for_reply(self):
        sid, worker_sid = 'native-team-first-order', 'native-new-reviewer'
        cfg = teams.daily_dev_preset()
        reviewer = next(r for r in cfg['roles'] if r['id'] == 'reviewer')
        reviewer['harness'] = 'app'
        self.board.sessions[sid] = {'session_id': sid, 'cwd': str(self.workspace), 'provider': 'antigravity'}
        self.board.sessions[worker_sid] = {
            'session_id': worker_sid, 'native_session_id': worker_sid,
            'provider': 'antigravity', 'endpoint': 'antigravity_app',
        }
        teams.enable_team_session(sid, cfg)
        role = team_orchestrator.apply_step_effort_override(reviewer, 'medium')

        def launch(job, **_):
            self.assertEqual((job['kind'], job['model']), ('new_conversation', role['model']))
            team_orchestrator.antigravity_launches(self.board)[job['launch_id']]['session_id'] = worker_sid
            return {'ok': True}

        with patch.object(team_orchestrator, 'direct_bridge_available', return_value=True), \
             patch.object(team_orchestrator, 'run_direct_agentapi_job', side_effect=launch), \
             patch.object(team_orchestrator, 'schedule_hide_background_conversation'), \
             patch.object(team_orchestrator, '_notify_role_delegation'), \
             patch.object(team_orchestrator, '_await_worker_reply', side_effect=RuntimeError('等待回复超时')):
            with self.assertRaisesRegex(RuntimeError, '等待回复超时'):
                team_orchestrator._execute_role_step(self.board, sid, cfg, role, '核验', effort_override='medium')
        self.assertEqual(teams.get_team_session(sid)['workers'][role['id']]['app_model'], role['model'])
        self.assertFalse(teams.list_ledger_entries(sid))

    def test_worker_model_migration_and_delivery_order(self):
        sid = 'legacy-worker-model'
        cfg = teams.validate_team_config(teams.daily_dev_preset())
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as conn, conn:
            old_schema = teams._SCHEMA.replace('    app_model TEXT,\n', '').replace(
                '    app_model_sent_at REAL NOT NULL DEFAULT 0,\n', '',
            )
            conn.executescript(old_schema)
            conn.execute('INSERT INTO team_sessions VALUES(?,?,?,?)', (sid, json.dumps(cfg), '{}', 1))
            conn.execute(
                'INSERT INTO team_workers VALUES(?,?,?,?,?,?,?,?)',
                (sid, 'reviewer', 'old-worker', 'antigravity', 'old-native', 17, 1, 1),
            )
        self.assertIsNone(teams.get_team_session(sid)['workers']['reviewer']['app_model'])
        teams.record_worker_app_model('old-worker', 'latest', sent_at=3)
        teams.record_worker_app_model('old-worker', 'late-ack-of-old-send', sent_at=2)
        teams.bind_worker_session(sid, 'reviewer', 'old-worker', 'antigravity', 'old-native')
        worker = teams.get_team_session(sid)['workers']['reviewer']
        self.assertEqual((worker['app_model'], worker['cursor_seq']), ('latest', 17))
        teams.bind_worker_session(sid, 'reviewer', 'different-worker', 'antigravity', 'new-native')
        self.assertIsNone(teams.get_team_session(sid)['workers']['reviewer']['app_model'])

    def test_native_resume_requires_consecutive_ready_polls_and_current_checkpoint(self):
        sid = 'af59ac3d-31c0-45ee-9da4-9f5d38a1c5a6'
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
        teams.enable_team_session(sid, cfg)
        cp = {'kind': 'harness_unavailable', 'blocked_host': 'codex', 'checkpoint_id': 'cp-test',
              'auto_resume_until': time.time() + 1800}
        teams.update_team_state(sid, status='paused_checkpoint', checkpoint=cp)
        candidates = {sid: cp}
        running, release = Event(), Event()

        def run(*args, **kwargs):
            running.set()
            self.assertTrue(release.wait(timeout=5))
            return 'completed'

        with patch.object(team_orchestrator, '_run_pipeline_flow', side_effect=run) as flow, \
             patch.object(team_orchestrator, 'check_native_harness_ready',
                          side_effect=[(True, 'ready', {}), (False, 'offline', {}),
                                       (True, 'ready', {}), (True, 'ready', {})]) as health:
            steady = set()
            for _ in range(3):
                steady = team_orchestrator._poll_native_resume(self.board, candidates, steady)
                self.assertFalse(team_orchestrator.is_team_run_active(sid))
            try:
                team_orchestrator._poll_native_resume(self.board, candidates, steady)
                self.assertTrue(running.wait(timeout=3))
                team_orchestrator._poll_native_resume(self.board, candidates, steady)
                self.assertEqual(health.call_count, 4)
                self.assertEqual(flow.call_count, 1)
                self.assertEqual(flow.call_args.kwargs['harness_override'], 'app')
                with self.assertRaises(team_orchestrator.TeamBusyError):
                    team_orchestrator.start_team_turn(
                        self.board, sid, resume_checkpoint=True, expected_checkpoint_id=cp['checkpoint_id'],
                    )
            finally:
                release.set()
                self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

        with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, 'ready', {})) as health:
            expired = dict(cp, auto_resume_until=time.time() - 1)
            teams.update_team_state(sid, status='paused_checkpoint', checkpoint=expired)
            self.assertFalse(team_orchestrator._poll_native_resume(self.board, {sid: expired}, set()))
            health.assert_not_called()
            for status, checkpoint in (('stopped', None), ('paused_checkpoint', dict(cp, checkpoint_id='new'))):
                with self.subTest(status=status):
                    teams.update_team_state(sid, status=status, checkpoint=checkpoint)
                    self.assertFalse(team_orchestrator._poll_native_resume(self.board, candidates, steady))
                    self.assertFalse(team_orchestrator.is_team_run_active(sid))

    def test_startup_native_pause_watch_preserves_original_deadline(self):
        cfg = teams.daily_dev_preset()
        recent = 'af59ac3d-31c0-45ee-9da4-9f5d38a1c5a7'
        expired = 'af59ac3d-31c0-45ee-9da4-9f5d38a1c5a8'
        now = time.time()
        for sid, paused_at in ((recent, now - 60), (expired, now - 1900)):
            teams.enable_team_session(sid, cfg)
            cp = {'kind': 'harness_unavailable', 'blocked_host': 'codex', 'checkpoint_id': 'legacy'}
            with patch.object(teams, 'time', SimpleNamespace(time=lambda: paused_at)):
                teams.append_ledger_entry(sid, 'checkpoint', '原生未连接', meta=cp)
            teams.update_team_state(sid, status='paused_checkpoint', checkpoint=cp)
        with patch.object(team_orchestrator, '_ensure_native_resume_watcher') as watch:
            team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        watch.assert_called_once_with(self.board, [recent])
        cp = teams.get_team_session(expired)['state']['checkpoint']
        self.assertEqual(cp['auto_resume_until'], cp['paused_at'] + 1800)
        self.assertLess(cp['auto_resume_until'], now)

    def test_workspace_snapshot_keeps_literal_utf8_paths_and_rename_destinations(self):
        (self.workspace / '.git').mkdir()
        paths_in_status = ['冷启动说明.md', ' 带空格 -> 名称.txt ', '双引号"与换行\n.txt']
        for name in paths_in_status:
            (self.workspace / name).write_text('内容', encoding='utf-8')
        status = f'?? {paths_in_status[0]}\0R  {paths_in_status[1]}\0old name.txt\0 M {paths_in_status[2]}\0'
        with patch.object(team_orchestrator.subprocess, 'run') as run:
            run.return_value.returncode = 0
            run.return_value.stdout = status.encode('utf-8')
            snap = team_orchestrator._snapshot_workspace_files(str(self.workspace))
        args = run.call_args.args[0]
        self.assertIn('core.quotepath=false', args)
        self.assertIn('-z', args)
        self.assertEqual(set(snap), set(paths_in_status))
        self.assertEqual([snap[name][0] for name in paths_in_status], ['??', 'R ', ' M'])
        for name in paths_in_status:
            st = (self.workspace / name).stat()
            self.assertEqual(snap[name][1:], (st.st_mtime_ns, st.st_size))

    def test_catalog_seeds_and_supports_arbitrary_custom_roles_and_reset(self):
        cat = teams.load_catalog(self.data)
        self.assertEqual([preset['id'] for preset in cat['presets']], ['tiered-dev', 'tiered-dev-claude', 'tiered-dev-company'])
        self.assertEqual(cat['presets'][0]['name'], '私人gemini 职级梯队')
        self.assertEqual(len(cat['roles']), 9)
        self.assertEqual(cat['presets'], teams.default_seed_presets())
        self.assertEqual(cat['roles'], teams.default_seed_roles())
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
        self.assertEqual(restored['presets'], cat['presets'])
        self.assertEqual(restored['roles'], cat['roles'])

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
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'arch-full')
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
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')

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
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'smart-hub')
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
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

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

    def _mode_switch_fixture(self, *, virtual, provider='codex'):
        root_sid = ('a1111111-1111-4111-8111-111111111111' if virtual
                    else 'a5555555-5555-4555-8555-555555555555')
        native_id = 'a2222222-2222-4222-8222-222222222222' if virtual else root_sid
        worker_sid = session_hosts.register(provider, native_id, str(self.workspace))
        cfg = teams.daily_dev_preset()
        now = time.time()
        for sid in {root_sid, worker_sid}:
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'codex', 'status': 'completed',
                'created_at': now, 'updated_at': now, 'last_activity_at': now, 'observed_by_board': True,
            }
        self.board.sessions[root_sid]['is_team_root'] = virtual
        self.board.sessions[worker_sid].update(provider=provider, native_session_id=native_id)
        native = [
            {'role': 'user', 'text': '协作前的问题'},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '协作前的回答'},
        ]
        teams.enable_team_session(
            root_sid, cfg, virtual_root=virtual,
            baseline_messages=None if virtual else native,
            bind_role_id='lead', bind_worker_sid=None if virtual else root_sid, bind_provider='codex',
        )
        if virtual:
            teams.bind_worker_session(root_sid, 'lead', worker_sid, provider, native_id)
            teams.append_ledger_entry(root_sid, 'user', '开始协作')
        teams.append_ledger_entry(root_sid, 'role_reply', '主控交付', role_id='lead')
        teams.append_ledger_entry(root_sid, 'role_reply', '审查回执', role_id='reviewer')
        handler = object.__new__(web_handler.Handler)
        handler.server = self.board
        handler.read_browser_json = Mock(return_value={'action': 'disable'})
        handler.send_json = Mock()
        handler.from_local_browser = Mock(return_value=False)
        handler.current_principal = Mock(return_value=SimpleNamespace(kind='local_browser', authenticated=True))
        return root_sid, worker_sid, cfg, native, handler

    def test_mode_switch_preserves_container_and_upgraded_session_history(self):
        for virtual in (True, False):
            with self.subTest(virtual=virtual):
                root_sid, worker_sid, _, native, handler = self._mode_switch_fixture(virtual=virtual)
                before = teams.list_ledger_entries(root_sid)
                teams.update_team_state(root_sid, status='paused_checkpoint', checkpoint={'kind': 'test'})
                with patch('tatai.web.handlers.teams.read_raw_host_transcript', return_value={'messages': native}) as read_raw:
                    handler.handle_session_team_action(root_sid)
                    read_raw.assert_called_once_with(self.board, worker_sid)
                handler.send_json.assert_called_once_with(200, {'ok': True, 'team': None})
                self.assertFalse(teams.is_team_session(root_sid))
                self.assertNotIn(root_sid, teams.list_team_session_ids())
                self.assertTrue(teams.has_team_history(root_sid))
                self.assertIsNone(teams.public_session_info(root_sid))
                self.assertEqual(teams.resolve_single_model_target(root_sid), worker_sid)
                state = teams.get_team_session(root_sid)['state']
                self.assertEqual(state['single_model_baseline_count'], 2)
                self.assertEqual(state['status'], 'idle')
                self.assertIsNone(state['checkpoint'])
                self.assertIsNone(state['active_role_id'])
                self.assertIsNone(state['active_worker_sid'])
                self.assertGreater(state['disabled_at'], 0)
                self.assertFalse(teams.disable_team_session(root_sid))
                after = teams.list_ledger_entries(root_sid)
                self.assertEqual(after[:-1], before)
                self.assertEqual(after[-1]['meta'], {'kind': 'mode_divider', 'mode': 'single'})
                with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': native}):
                    messages = read_transcript(self.board, root_sid)['messages']
                self.assertEqual([m['text'] for m in messages[:-1]], [e['text'] for e in before])
                self.assertEqual(messages[-1]['team_meta']['kind'], 'mode_divider')
                self.assertEqual(worker_sid in teams.all_hidden_worker_session_ids(), virtual)
                with self.assertRaisesRegex(RuntimeError, '未启用'):
                    team_orchestrator.start_team_turn(self.board, root_sid, prompt='禁止启动编排')

    def test_disabled_container_routes_single_model_interactions_and_reopens_with_delta(self):
        root_sid, worker_sid, cfg, native, handler = self._mode_switch_fixture(virtual=True, provider='claude')
        with patch('tatai.web.handlers.teams.read_raw_host_transcript', return_value={'messages': native}):
            handler.handle_session_team_action(root_sid)
        self.assertEqual(handler.send_json.call_args.args[0], 200)
        match = Mock()
        match.group.return_value = root_sid
        self.assertIn(worker_sid, teams.all_hidden_worker_session_ids())
        with patch.object(team_orchestrator, 'read_raw_host_transcript',
                          side_effect=lambda board, sid: {'messages': native, 'revision': len(native)}):

            stamp_before = content_stamp(self.board, self.board.sessions[root_sid])
            sent = {'role': 'user', 'text': '单模型追问', 'request_id': 'single-1'}

            def send_native(sid):
                self.assertEqual(sid, worker_sid)
                self.board.followups[sid] = {'status': 'running', 'client_request_id': 'single-1'}
                self.board.update_followup(sid, status='running')
                native.append(sent)
                handler.send_json(202, {'ok': True, 'client_request_id': 'single-1'})

            # Stub the native turn boundary; use the production board routes and dispatcher.
            handler._handle_cli_host_followup = Mock(side_effect=lambda sid, provider, **kw: send_native(sid))
            seq = self.board.event_seq
            routes.post_followup(handler, '', match)
            handler._handle_cli_host_followup.assert_called_once_with(
                worker_sid, 'claude', request_session_id=root_sid,
            )
            self.assertGreater(self.board.event_seq, seq)
            self.assertEqual(handler.send_json.call_args.args[0], 202)
            self.assertNotEqual(stamp_before, content_stamp(self.board, self.board.sessions[root_sid]))
            self.assertEqual(read_transcript(self.board, root_sid)['messages'][-1], sent)

            with patch('tatai.web.handlers.followups.restore_claude_followup',
                       return_value={'status': 'running', 'client_request_id': 'single-1'}):
                routes.get_followup(handler, '', match)
            self.assertEqual(handler.send_json.call_args.args[1]['followup']['client_request_id'], 'single-1')

            handler.handle_claude_answer = Mock()
            handler.handle_claude_stop = Mock()
            routes.get_questions(handler, '', match)
            self.assertTrue(handler.send_json.call_args.args[1]['connected'])
            routes.post_questions(handler, '', match)
            routes.post_interrupt(handler, '', match)
            handler.handle_claude_answer.assert_called_once_with(worker_sid)
            handler.handle_claude_stop.assert_called_once_with(worker_sid)
            with patch.object(routes, '_installed_hosts_map', return_value={}), patch.object(
                routes, 'can_sync_private_ui_preferences', return_value=False,
            ):
                routes.get_sessions(handler, '', None)
            rows = handler.send_json.call_args.args[1]['sessions']
            self.assertEqual([task['session_id'] for task in rows], [root_sid])
            self.assertEqual(rows[0]['status'], 'running')
            self.assertEqual(rows[0]['provider'], 'claude')
            self.assertEqual(rows[0]['updated_at'], self.board.sessions[worker_sid]['updated_at'])
            self.assertNotIn('team', rows[0])

            handler.read_browser_json.return_value = {'action': 'enable', 'team': cfg}
            handler.handle_session_team_action(root_sid)
            self.assertEqual(handler.send_json.call_args.args[0], 409)
            native.append({'role': 'assistant', 'phase': 'commentary', 'text': '', 'tool_steps': [{'title': '查询'}]})
            native.append({'role': 'assistant', 'phase': 'final_answer', 'text': '单模型回复'})
            self.board.update_followup(worker_sid, status='completed')
            single_timeline = read_transcript(self.board, root_sid)['messages']
            handler.handle_session_team_action(root_sid)

        self.assertEqual(handler.send_json.call_args.args[0], 200)
        self.assertTrue(teams.is_team_session(root_sid))
        self.assertIsNone(teams.resolve_single_model_target(root_sid))
        info = teams.get_team_session(root_sid)
        self.assertNotIn('disabled_at', info['state'])
        entries = teams.list_ledger_entries(root_sid)
        self.assertEqual(info['workers']['lead']['cursor_seq'], entries[-1]['seq'])
        self.assertEqual(info['workers']['lead']['worker_session_id'], worker_sid)
        self.assertEqual(entries[-1]['meta'], {'kind': 'mode_divider', 'mode': 'team'})
        timeline = read_transcript(self.board, root_sid)['messages']
        self.assertEqual(timeline[:-1], single_timeline)
        self.assertEqual([m['text'] for m in timeline].count('单模型追问'), 1)

    def test_disabled_virtual_root_with_no_worker_has_clear_followup_fallback(self):
        sid = 'a3333333-3333-4333-8333-333333333333'
        teams.enable_team_session(sid, teams.daily_dev_preset(), virtual_root=True)
        self.board.sessions[sid] = {'session_id': sid}
        handler = object.__new__(web_handler.Handler)
        handler.server = self.board
        handler.current_principal = Mock(return_value=SimpleNamespace(kind='local_browser'))
        handler.read_browser_json = Mock(return_value={'action': 'disable'})
        handler.send_json = Mock()
        handler.handle_session_team_action(sid)
        self.assertEqual(handler.send_json.call_args.args[0], 200)
        self.assertEqual(len(read_transcript(self.board, sid)['messages']), 1)
        handler.handle_followup(sid)
        status, response = handler.send_json.call_args.args
        self.assertEqual(status, 409)
        self.assertIn('尚未创建主控底层会话', response['error'])

    def test_legacy_deleted_team_row_still_exposes_ledger_and_later_raw_messages(self):
        sid = 'a4444444-4444-4444-8444-444444444444'
        teams.append_ledger_entry(sid, 'user', '旧版协作历史')
        cutoff = teams.list_ledger_entries(sid)[-1]['created_at']
        native = [
            {'role': 'user', 'text': '协作前重复记录', 'timestamp': cutoff - 1},
            {'role': 'user', 'text': '退出后的消息', 'timestamp': cutoff + 1},
        ]
        self.assertFalse(teams.is_team_session(sid))
        self.assertTrue(teams.has_team_history(sid))
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': native}):
            self.assertEqual([m['text'] for m in read_transcript(self.board, sid)['messages']],
                             ['旧版协作历史', '退出后的消息'])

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
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'ui-cua-loop')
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
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'ui-cua-loop')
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
             patch.object(team_orchestrator, 'codex_app_runs_unattended', return_value=True), \
             patch.object(team_orchestrator, 'resolve_codex_cli', return_value='/opt/homebrew/bin/codex'), \
             patch.object(team_orchestrator, 'codex_project_for', return_value='proj-test'), \
             patch.object(self.board, 'available_models', return_value=[]), \
             patch.object(team_orchestrator, 'AppServerBridge', FakeAppServerBridge):
            team_orchestrator.start_team_turn(self.board, sid, prompt='请重构设置面板并实机验收')
            settled = _wait_until(lambda: not team_orchestrator.is_team_run_active(sid), timeout=6.0)
            pub_now = teams.public_session_info(sid, data_dir=self.data)
            self.assertTrue(settled, f'team never settled: {pub_now}')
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
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'ui-cua-loop')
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

    def test_worker_attempt_surfaces_and_drains_hook_diagnostics_even_with_empty_reply(self):
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'fast-dev')
        role = next(role for role in cfg['roles'] if role['id'] == cfg['coordinator_role'])
        extension = hook_bridge.archive_bridge.HookExtension(
            'test-archive', 'test archive', 'http://127.0.0.1:1', None, frozenset({'hook_policy'}),
        )
        for index, reply in enumerate(('处理完成', '')):
            with self.subTest(reply=reply):
                root_sid = f'aaaaaaaa-1111-4222-8333-44444444444{index}'
                worker_sid = f'bbbbbbbb-1111-4222-8333-44444444444{index}'
                self.board.sessions[root_sid] = {'cwd': str(self.workspace), 'provider': 'antigravity'}
                teams.enable_team_session(root_sid, cfg, data_dir=self.data)

                def worker(*_):
                    for _ in range(3 if reply else 2):
                        hook_bridge.request_policy(self.board, {
                            'hook_event_name': 'PreToolUse', 'provider': 'antigravity', 'session_id': worker_sid,
                            'team_root_session_id': root_sid, 'is_coordinator': True, 'tool_name': 'read_file',
                        })
                    return reply, worker_sid

                with patch.object(hook_bridge, '_hook_bridge_disabled', return_value=False), \
                        patch.object(hook_bridge.archive_bridge, 'hook_extensions', return_value=[extension]), \
                        patch.object(hook_bridge, '_request_extension',
                                     return_value={'permissionDecision': 'deny', 'reason': '等待入口登记'}):
                    args = (self.board, root_sid, cfg, role, '运行测试')
                    options = {'worker_executor': worker}
                    if reply:
                        team_orchestrator._execute_role_attempt(*args, **options)
                    else:
                        with self.assertRaisesRegex(RuntimeError, '未返回任何有效内容'):
                            team_orchestrator._execute_role_attempt(*args, **options)
                rows = [row for row in teams.list_ledger_entries(root_sid)
                        if row['meta'].get('event') == 'hook_policy_diagnostic']
                self.assertEqual(len(rows), 1)
                for detail in ('test-archive', '等待入口登记', '已熔断' if reply else '未熔断'):
                    self.assertIn(detail, rows[0]['text'])
                self.assertEqual(rows[0]['meta']['worker_session_id'], worker_sid)
                self.assertEqual(hook_bridge.get_policy_diagnostics(self.board, session_id=worker_sid), [])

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
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'fast-dev')
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        team_orchestrator.start_team_turn(
            self.board, sid, prompt='执行测试', worker_executor=lambda role, fp, ins: ('   ', 'bbbbbbbb-1111-4222-8333-444444444444')
        )
        self.assertTrue(_wait_until(lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'failed'))
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertIn('未返回任何有效内容', pub['last_error'])

        # Startup recovery marks stale `running` team sessions as `failed`
        turn_id = 'workflow_restart-test'
        followup_outbox.upsert(turn_id, sid, 'team', '检查', state='delivered')
        followup_outbox.reconcile(sid, [{'role': 'user', 'request_id': turn_id}])
        teams.update_team_state(sid, status='running', active_role_id='coder', last_error=None,
                                turn_read_only=True, turn_id=turn_id, checkpoint={'turn_read_only': True})
        self.board.sessions[sid]['status'] = 'running'
        count = team_orchestrator.reconcile_interrupted_team_sessions(self.board)
        self.assertEqual(count, 1)
        pub_after = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_after['status'], 'failed')
        state = teams.get_team_session(sid)['state']
        self.assertFalse(state['turn_read_only'])
        self.assertIsNone(state['turn_id'])
        self.assertIsNone(state['checkpoint'])
        self.assertEqual(followup_outbox.request_status(sid, turn_id), {'status': 'failed', 'landed': True})
        self.assertIn('重启', pub_after['last_error'])
        self.assertEqual(self.board.sessions[sid]['status'], 'completed')

    def test_daily_dev_v3_adds_roles_without_overwriting_customizations_or_live_sessions(self):
        previous = teams.validate_team_config(teams.daily_dev_preset())
        previous.pop('final_gate')
        previous.pop('stage_budget_minutes')
        previous['stage_budget_uncached_tokens'] = 0
        previous['roles'] = [r for r in previous['roles'] if r['id'] not in ('researcher', 'ops')]
        existing = {r['id']: r for r in previous['roles']}
        existing['coder'].update(host='claude', model='sonnet', effort='max', enabled=False, prompt='用户编写规范')
        existing['qa'].update(enabled=False, effort='low', prompt='用户的移动场景')
        existing['lead']['prompt'] = '你是本编队的总控架构师、大白话需求翻译官与最终验收官：\n\n保留我的专用验收规则。'
        existing['reviewer'].update(harness='app', model='用户模型', prompt='用户审查规范')
        root_sid = 'existing-team'
        teams.enable_team_session(root_sid, previous, data_dir=self.data)
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v3'")
            db.execute("DELETE FROM team_roles WHERE role_id IN ('ops', 'researcher')")
            db.execute("INSERT INTO team_presets VALUES('daily-dev', ?, -1, 1)", (json.dumps(previous),))
            db.execute("UPDATE team_sessions SET config_json=? WHERE root_session_id=?", (json.dumps(previous), root_sid))
        after = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
        by_role = {r['id']: r for r in after['roles']}
        self.assertEqual(list(by_role), ['lead', 'researcher', 'coder', 'ops', 'qa', 'operator', 'reviewer'])
        for role_id in ('coder', 'qa'):
            self.assertEqual(by_role[role_id], existing[role_id])
        self.assertEqual(by_role['reviewer'], dict(existing['reviewer'], harness='auto'))
        self.assertEqual(by_role['lead']['prompt'], existing['lead']['prompt'])
        self.assertEqual(after['final_gate'], teams.DEFAULT_FINAL_GATE)
        self.assertEqual(after['stage_budget_minutes'], 90)
        self.assertEqual(after['stage_budget_uncached_tokens'], 0)
        self.assertEqual(teams.get_team_session(root_sid, self.data)['config']['roles'], previous['roles'])
        self.assertEqual(teams.get_team_session(root_sid, self.data)['config']['final_gate'], teams.DEFAULT_FINAL_GATE)
        self.assertTrue({'researcher', 'ops', 'qa'} <= {r['id'] for r in teams.load_catalog(self.data)['roles']})

    def test_stage_budget_config_normalizes_integer_limits(self):
        cfg = teams.daily_dev_preset()
        for preset in (cfg, teams._tiered_dev_v1_preset(), teams.tiered_dev_preset(),
                       teams.load_default_team_catalog()['presets'][0]):
            self.assertEqual(preset['stage_budget_minutes'], 90)
            self.assertEqual(preset['stage_budget_uncached_tokens'], 10_000_000)

        for value in (None, '', 'invalid', True, False, 1.5, [], {}):
            with self.subTest(value=value):
                validated = teams.validate_team_config(dict(
                    cfg, stage_budget_minutes=value, stage_budget_uncached_tokens=value,
                ))
                self.assertEqual(validated['stage_budget_minutes'], 90)
                self.assertEqual(validated['stage_budget_uncached_tokens'], 10_000_000)

        for minutes, tokens, expected in (
            (0, 0, (0, 0)), ('120', '5500000', (120, 5_500_000)),
            (1441, 100_000_001, (1440, 100_000_000)), (-1, -1, (0, 0)),
        ):
            with self.subTest(minutes=minutes, tokens=tokens):
                validated = teams.validate_team_config(dict(
                    cfg, stage_budget_minutes=minutes, stage_budget_uncached_tokens=tokens,
                ))
                self.assertEqual((validated['stage_budget_minutes'], validated['stage_budget_uncached_tokens']), expected)

    def test_legacy_stage_budget_fields_inherit_preset_edits(self):
        cfg = dict(teams.daily_dev_preset(), id='custom-stage-budget', stage_budget_minutes=120,
                   stage_budget_uncached_tokens=5_500_000)
        teams.save_catalog({'presets': [cfg]})
        snapshot = dict(cfg)
        snapshot.pop('stage_budget_minutes')
        snapshot.pop('stage_budget_uncached_tokens')
        inherited, customized = 'legacy-stage-budget', 'legacy-stage-budget-override'
        for sid, raw in ((inherited, snapshot), (customized, dict(snapshot, stage_budget_uncached_tokens=0))):
            teams.enable_team_session(sid, cfg)
            with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
                db.execute('UPDATE team_sessions SET config_json=? WHERE root_session_id=?', (json.dumps(raw), sid))

        public = teams.public_session_info(inherited)
        self.assertEqual((public['stage_budget_minutes'], public['stage_budget_uncached_tokens']), (120, 5_500_000))
        teams.save_catalog({'presets': [dict(cfg, stage_budget_minutes=180, stage_budget_uncached_tokens=10_000_000)]})
        for sid, tokens in ((inherited, 10_000_000), (customized, 0)):
            public = teams.public_session_info(sid, slim=True)
            self.assertEqual((public['stage_budget_minutes'], public['stage_budget_uncached_tokens']), (180, tokens))

    def test_session_config_update_preserves_omitted_stage_budget_fields(self):
        sid = 'stage-budget-partial-update'
        cfg = teams.tiered_dev_preset()
        teams.enable_team_session(sid, dict(cfg, stage_budget_minutes=0, stage_budget_uncached_tokens=5_500_000))

        submitted = dict(cfg, description='更新会话描述')
        submitted.pop('stage_budget_minutes')
        submitted.pop('stage_budget_uncached_tokens')
        teams.update_team_session_config(sid, submitted)

        updated = teams.get_team_session(sid)['config']
        self.assertEqual(updated['description'], submitted['description'])
        self.assertEqual(updated['stage_budget_minutes'], 0)
        self.assertEqual(updated['stage_budget_uncached_tokens'], 5_500_000)

    def test_stage_budget_soft_notice_migration_raises_only_factory_token_default(self):
        teams.ensure_seeded(self.data)
        daily = dict(teams.daily_dev_preset(), stage_budget_uncached_tokens=3_500_000)
        tiered = dict(teams.tiered_dev_preset(), stage_budget_uncached_tokens=5_500_000)
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_stage_budget_soft_notice_v1'")
            db.execute("INSERT OR REPLACE INTO team_presets VALUES('daily-dev', ?, -1, 1)", (json.dumps(daily),))
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='tiered-dev'", (json.dumps(tiered),))
        presets = {p['id']: p for p in teams.load_catalog(self.data)['presets']}
        self.assertEqual(presets['daily-dev']['stage_budget_uncached_tokens'], 10_000_000)
        self.assertEqual(presets['tiered-dev']['stage_budget_uncached_tokens'], 5_500_000)

    def test_daily_dev_v3_upgrades_only_factory_prompts_and_preserves_mention_conflicts(self):
        teams.ensure_seeded(self.data)
        preset = teams.validate_team_config(teams.daily_dev_preset())
        preset['roles'] = [role for role in preset['roles'] if role['id'] not in {'ops', 'researcher'}]
        preset['roles'].append(dict(preset['roles'][1], id='custom-ops', mention='OPS'))
        v1, v2 = teams._DAILY_DEV_LEGACY_LEAD_PROMPTS
        for legacy, upgraded in ((v1, True), (v2, True), (v1 + '\n用户要求先验证', False)):
            with self.subTest(upgraded=upgraded, prompt=legacy[:24]):
                prompt = '\n' + legacy.replace('\n', '\n  \n') + '\t'
                preset['roles'][0]['prompt'] = prompt
                with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
                    db.execute("DELETE FROM team_meta WHERE key IN ('seed_daily_dev_v2', 'seed_daily_dev_v3')")
                    db.execute("INSERT OR REPLACE INTO team_presets VALUES('daily-dev', ?, -1, 1)",
                               (json.dumps(preset),))
                migrated = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == 'daily-dev')
                expected = teams.daily_dev_preset()['roles'][0]['prompt'] if upgraded else prompt
                self.assertEqual(migrated['roles'][0]['prompt'], expected)
                self.assertEqual([r['id'] for r in migrated['roles'] if r['mention'].casefold() == 'ops'], ['custom-ops'])
                self.assertIn('researcher', [r['id'] for r in migrated['roles']])
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db, db:
            db.execute("DELETE FROM team_meta WHERE key='seed_daily_dev_v3'")
            db.execute("UPDATE team_presets SET spec_json=? WHERE preset_id='daily-dev'", ('{"roles":[null]}',))
        teams.ensure_seeded(self.data)
        with closing(sqlite3.connect(self.data / 'teams.sqlite3')) as db:
            stored = db.execute("SELECT spec_json FROM team_presets WHERE preset_id='daily-dev'").fetchone()[0]
        self.assertEqual(stored, '{"roles":[null]}')

    def test_acceptance_control_blocks_and_partial_stream_are_hidden(self):
        self.assertEqual(teams.clean_display_reply(
            '开始<TOWER-ACCEPTANCE data-id="x"><item>私有内容</item></TOWER-ACCEPTANCE >结束</tower-acceptance>'
        ), '开始结束')
        self.assertEqual(
            teams.parse_acceptance_directives('<tower-acceptance data-id="x"><item>验收内容</item></tower-acceptance>'),
            ['验收内容'],
        )
        for partial in ('<tower-accept', '<tower-acceptance data-id="x"', '<tower-acceptance >\n<item>半截内容',
                        '</tower-acceptance'):
            self.assertEqual(teams.clean_display_reply('可见内容' + partial), '可见内容')

        sid = 'gate-hidden-protocol'
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity', 'cwd': str(self.workspace)}
        teams.enable_team_session(sid, teams.daily_dev_preset())
        raw_reply = '最终可见内容<tower-acceptance debug><tower-delegate to="ops">不得派单</tower-delegate>'
        self.assertEqual(teams.parse_delegations(raw_reply, teams.daily_dev_preset()['roles']), [])
        worker = Mock(return_value=(raw_reply, None))
        team_orchestrator.start_team_turn(self.board, sid, prompt='继续', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        worker.assert_called_once()
        self.assertEqual(teams.list_acceptance_items(sid), [])
        self.assertEqual(team_orchestrator.read_team_transcript(self.board, sid)['messages'][-1]['text'], '最终可见内容')
        teams.update_team_state(sid, status='running', active_role_id='ops', active_worker_sid='ops-live')
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'commentary', 'text': raw_reply}],
        }):
            live = team_orchestrator.read_team_transcript(self.board, sid)['messages'][-1]
        self.assertEqual(live['team_meta']['kind'], 'role_live')
        self.assertEqual(live['text'], '最终可见内容')

    def test_coordinator_prompt_has_symmetric_authorization_boundary(self):
        for factory in (teams.daily_dev_preset, teams.tiered_dev_preset):
            cfg = teams.validate_team_config(factory())
            role = next(r for r in cfg['roles'] if r['id'] == teams.coordinator_role_id(cfg))
            with self.subTest(preset=cfg['id']):
                prompt, _ = teams.build_worker_prompt_with_delta(
                    'auth-boundary', cfg, role, '继续', is_coordinator=True,
                    allow_delegation=True, data_dir=self.data,
                )
                for rule in (
                    '仅提问、质疑、指出痛点或聊观点且无改动指令', '先答复或给方案', '禁派单改码部署',
                    '明确下令且路径清晰，或方案已确认', '禁形式确认', '授权内直推验收',
                    '扩范围、新增未授权操作、多方向取舍、推翻方案、不可逆高危或无法解阻',
                    '<tower-design-confirm/>',
                ):
                    self.assertIn(rule, prompt)
                self.assertNotIn('咨询直答，常规直派', prompt)
                self.assertNotIn('正常推进直派执行', prompt)

    def test_untrusted_coordinator_directives_do_not_write_goals(self):
        sid = 'acceptance'
        cfg = teams.daily_dev_preset()
        raw_text = '请实施并验收。\n1. 耗时必须在30秒以内。\n- 必须覆盖三个案例。'
        goal_ledger.record_user_message(sid, raw_text, data_dir=self.data)
        item = goal_ledger.add_item(sid, 'north_star', '耗时必须在30秒以内。', data_dir=self.data)
        reply = ('交付草稿<tower-acceptance><item>耗时必须在30秒以内</item>'
                 '<item>打包必须通过签名校验</item></tower-acceptance>')
        self.assertEqual(teams.clean_display_reply(reply), '交付草稿')
        view = goal_ledger.get_session_ledger(sid, data_dir=self.data)
        self.assertEqual([(row['item_key'], row['status']) for row in view['items']], [(item['item_key'], 'pending')])
        self.assertEqual([row['text'] for row in view['pending_messages']], [raw_text])
        prompt, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, cfg['roles'][0], '继续', user_goal='保留目标', is_coordinator=True,
        )
        self.assertIn('会话目标账本', prompt)
        self.assertIn(raw_text, prompt)
        self.assertNotIn('打包必须通过签名校验', prompt)

    def test_cold_gate_pass_rework_fuse_and_error(self):
        for index, (limit, verdicts, expected, do_repair) in enumerate((
            (2, ['PASS'], ['PASS'], True),
            (1, ['REJECT', 'PASS'], ['REJECT', 'PASS'], True),
            (0, ['REJECT'], ['FUSE_WARNING'], True),
            (1, ['REJECT', 'REJECT'], ['REJECT', 'FUSE_WARNING'], True),
            (2, ['REJECT', 'REJECT'], ['REJECT', 'FUSE_WARNING'], True),
            # A second rejection still surfaces the draft when no new receipt was produced.
            (2, ['REJECT', 'REJECT'], ['REJECT', 'FUSE_WARNING'], False),
            (0, ['ERROR'], ['ERROR'], False),
            (2, ['PASS_WITH_ADVISORY'], ['PASS'], False),
        )):
            with self.subTest(expected=expected):
                sid = f'gate-{index}'
                cfg = teams.daily_dev_preset()
                cfg['max_hops'] = 4 if limit == 2 else 2
                cfg['final_gate']['max_rejections'] = limit
                self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                            'cwd': str(self.workspace), 'status': 'completed'}
                teams.enable_team_session(sid, cfg)
                teams.upsert_acceptance_items(sid, ['耗时必须在30秒以内。'])
                calls = []
                issued = []

                def worker(role, prompt, instruction):
                    calls.append((role['id'], instruction))
                    if role['id'] == 'ops':
                        return ('原始回执：端到端耗时 28 秒，三个案例均运行', None)
                    if len(calls) == 1:
                        return ('派发回测<tower-delegate to="ops">跑全链路</tower-delegate>', None)
                    if '终验门禁驳回单' in instruction and do_repair:
                        self.assertIn('证据不足', instruction)
                        self.assertIn('fallback="cli"', prompt)
                        return ('主控安排补测<tower-delegate to="ops">补跑全链路</tower-delegate>', None)
                    disclosure = '。移动端验收需要正式签名包，仍待验证' if verdicts == ['PASS_WITH_ADVISORY'] else ''
                    return (f'结单草稿 {len(calls)}：端到端 28 秒{disclosure}', None)

                def audit(target, cwd, **kwargs):
                    pub = teams.public_session_info(sid)
                    self.assertEqual(pub['active_role_id'], '__final_gate__')
                    self.assertEqual(pub['active_role_host'], 'codex')
                    self.assertEqual(pub['phase_label'], '任务交付核对中')
                    self.assertEqual(self.board.followups[sid]['status'], 'running')
                    transcript = team_orchestrator.read_team_transcript(self.board, sid)
                    self.assertFalse(any('结单草稿' in msg['text'] for msg in transcript['messages']))
                    self.assertIn('端到端耗时 28 秒', kwargs['receipts'][-1]['reply'])
                    self.assertEqual(kwargs['items'], [])
                    self.assertEqual(len(kwargs['receipts']), len(issued) + 1 if do_repair else 1)
                    issued.append(kwargs['draft'])
                    verdict = verdicts[len(issued) - 1]
                    if verdict == 'ERROR':
                        return {'verdict': 'ERROR', 'error': '测试超时'}
                    notes = [{
                        'category': 'unmet_criterion', 'item_key': '', 'reason': '移动端验收需要正式签名包',
                        'action_required': 'needs_user_waiver',
                    }] if verdict == 'PASS_WITH_ADVISORY' else []
                    reject = verdict == 'REJECT'
                    return final_gate._normalize_result({
                        'verdict': 'REJECT' if reject else 'PASS',
                        'summary': '证据不足' if reject else '回执已核对',
                        'hard_issues': [{
                            'category': 'unmet_criterion', 'item_key': '', 'reason': '证据不足',
                            'action_required': 'needs_execution',
                        }] if reject else [],
                        'advisory_notes': notes,
                    })

                with patch.object(final_gate, 'evaluate', side_effect=audit):
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt='请按实测回执结单，耗时必须在30秒以内。', worker_executor=worker,
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                pub = teams.public_session_info(sid)
                fused = expected[-1] == 'FUSE_WARNING'
                self.assertEqual(pub['status'], 'idle', pub['last_error'])
                self.assertIsNone(pub['last_error'])
                self.assertFalse(pub['checkpoint'])
                if fused:
                    self.assertEqual(pub['last_turn_outcome'], 'fuse_warning')
                self.assertIsNone(pub['phase_label'])
                self.assertEqual(pub['final_gate_state']['gate_verdict'], expected[-1])
                self.assertEqual(pub['acceptance_items'][0]['status'], 'pending')
                messages = team_orchestrator.read_team_transcript(self.board, sid)['messages']
                gates = [m['team_meta'] for m in messages if m.get('team_meta', {}).get('kind') == 'gate']
                drafts = [m['text'] for m in messages if '结单草稿' in m['text']]
                self.assertEqual([gate['gate_verdict'] for gate in gates], expected)
                rejections = expected.count('REJECT')
                self.assertEqual(pub['budget_hop_count'], rejections * (2 if do_repair else 1))
                self.assertEqual([gate['round'] for gate in gates], list(range(1, len(expected) + 1)))
                self.assertTrue(all(gate['max_rejections'] == min(1, limit) for gate in gates))
                self.assertEqual(drafts, issued[-1:])
                if verdicts[-1] == 'ERROR':
                    self.assertEqual(gates[-1]['error'], '测试超时')
                if verdicts[-1] == 'PASS_WITH_ADVISORY':
                    self.assertTrue(gates[-1]['advisory_only'])
                    self.assertIn('仍待验证', drafts[0])

    def test_fact_only_turn_does_not_retry_existing_acceptance_checks(self):
        sid = 'gate-fact-only'
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                    'cwd': str(self.workspace), 'status': 'completed'}
        teams.enable_team_session(sid, teams.daily_dev_preset())
        teams.upsert_acceptance_items(sid, ['必须覆盖三条全链路场景'])
        with patch.object(final_gate, 'evaluate') as evaluate:
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='请问现在回测到哪一步？',
                worker_executor=lambda *args: ('原始记录只有一次失败的回测', None),
            )
            self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        evaluate.assert_not_called()
        items = teams.list_acceptance_items(sid)
        self.assertEqual([item['status'] for item in items], ['pending'])
        self.assertEqual(teams.list_ledger_entries(sid)[-1]['text'], '原始记录只有一次失败的回测')

    def test_coordinator_reply_stays_visible_during_read_only_commit_and_waits_for_required_gate(self):
        answer = '核对完成，请按已验证的结果结单。'
        cases = (
            (True, '请按回执结单，并用 Mermaid 绘图', [['role_live'], ['role_live']]),
            (True, '请按回执结单', [[], []]),
            (False, '请按回执结单，并用 Mermaid 绘图', [[], [], []]),
        )
        for index, (read_only, prompt, expected_samples) in enumerate(cases):
            with self.subTest(read_only=read_only, prompt=prompt):
                sid = f'gate-reply-transition-{index}'
                self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                            'cwd': str(self.workspace), 'status': 'completed'}
                cfg = teams.daily_dev_preset()
                self.assertTrue(cfg['final_gate']['enabled'])
                teams.enable_team_session(sid, cfg, bind_role_id='lead', bind_worker_sid=sid,
                                          bind_provider='antigravity', bind_native_id=sid)
                teams.upsert_acceptance_items(sid, ['必须完成端到端核对'])
                settled = False
                samples = []
                commit_notifications = []

                def read_raw(board, worker_sid):
                    if not settled:
                        return {'messages': []}
                    phase = 'final_answer' if board.sessions[worker_sid]['status'] == 'completed' else 'commentary'
                    return {'messages': [{'role': 'assistant', 'phase': phase, 'text': answer}]}

                def reply_phases():
                    messages = team_orchestrator.read_team_transcript(self.board, sid)['messages']
                    return [(msg['team_meta']['kind'], msg['phase']) for msg in messages if msg['text'] == answer]

                def visible_replies():
                    return [kind for kind, phase in reply_phases() if phase == 'final_answer']

                bump_event_seq = self.board.bump_event_seq

                def capture_commit_notification():
                    bump_event_seq()
                    state = teams.get_team_session(sid)['state']
                    if state['status'] == 'running':
                        replies = reply_phases()
                        if ('role_reply', 'final_answer') in replies:
                            commit_notifications.append(replies)

                def settle_worker(*args):
                    nonlocal settled
                    settled = True
                    self.board.sessions[sid]['status'] = 'completed'
                    samples.append(visible_replies())
                    return answer

                extract_metrics = team_orchestrator._extract_step_turn_metrics

                def capture_before_commit(*args, **kwargs):
                    samples.append(visible_replies())
                    return extract_metrics(*args, **kwargs)

                def audit(*args, **kwargs):
                    samples.append(visible_replies())
                    return {'verdict': 'PASS', 'summary': '已核对', 'hard_issues': [], 'advisory_notes': []}

                with patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=read_raw), \
                     patch.object(team_orchestrator, '_launch_or_resume_antigravity_worker', return_value=(sid, 0, 'app')), \
                     patch.object(team_orchestrator, '_await_worker_reply', side_effect=settle_worker), \
                     patch.object(team_orchestrator, '_notify_role_delegation'), \
                     patch.object(team_orchestrator, '_extract_step_turn_metrics', side_effect=capture_before_commit), \
                     patch.object(self.board, 'bump_event_seq', side_effect=capture_commit_notification), \
                     patch.object(final_gate, 'evaluate', side_effect=audit) as evaluate:
                    team_orchestrator.start_team_turn(self.board, sid, prompt=prompt, turn_read_only=read_only)
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                    self.assertEqual(visible_replies(), ['role_reply'])
                self.assertEqual(samples, expected_samples)
                self.assertEqual(commit_notifications, [[('role_reply', 'final_answer')]])
                self.assertEqual(evaluate.call_count, 0 if read_only else 1)
                reply = next(msg for msg in team_orchestrator.read_team_transcript(self.board, sid)['messages']
                             if msg['text'] == answer)
                duration = reply['turn_metrics']['duration_ms']
                self.assertIs(type(duration), int)
                self.assertGreaterEqual(duration, 0)
                self.assertEqual(reply['team_meta']['turn_metrics']['duration_ms'], duration)

    def test_live_question_explanation_survives_draft_hold(self):
        sid = 'team-question-explanation'
        worker_sid = 'worker-question-explanation'
        cfg = teams.daily_dev_preset()
        self.board.sessions[sid] = {'provider': 'codex', 'status': 'running', 'is_team_root': True}
        self.board.sessions[worker_sid] = {'provider': 'antigravity', 'status': 'running', 'needs_input': True}
        teams.enable_team_session(sid, cfg, virtual_root=True)
        teams.update_team_state(sid, status='running', active_worker_sid=worker_sid,
                                active_role_id=teams.coordinator_role_id(cfg), hold_coordinator_draft=True)
        images = [{'url': '/fixture.png'}]
        explanation = {'role': 'assistant', 'phase': 'final_answer', 'text': '超时原因与恢复结果', 'images': images}
        pending = team_orchestrator.antigravity_waits(self.board)

        def project(*messages):
            with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': messages}):
                return team_orchestrator.read_team_transcript(self.board, sid)

        question_fields = [{'tool_steps': [{'kind': 'question'}]}, {'asks_question': True}]
        question_fields.extend(
            {'tool_steps': [{'name': f' {name.upper()} '}]}
            for name in ('ask_question', 'askuserquestion', 'request_user_input', 'request_user_input_async')
        )
        for fields in question_fields:
            with self.subTest(fields=fields):
                raw_message = dict(explanation, **fields)
                messages = project(raw_message)['messages']
                self.assertEqual(len(messages), 1)
                reply = messages[0]
                self.assertTrue(reply['asks_question'])
                self.assertEqual((reply['text'], reply['images']), (explanation['text'], images))
                self.assertEqual(reply['phase'], 'commentary')
                self.assertEqual(concise_messages(messages), messages)
                self.assertEqual(raw_message['phase'], 'final_answer')

        pending.open(worker_sid, 'approval', 60)
        self.assertEqual(project(explanation)['messages'], [])
        ordinary_tool = dict(explanation, tool_steps=[{'kind': 'read'}])
        held = project(ordinary_tool)
        hidden = held['messages'][0]
        self.assertEqual((hidden['text'], hidden['phase'], hidden['images']), ('', 'commentary', []))
        self.assertNotIn('asks_question', hidden)

        question = pending.open(worker_sid, 'question', 60)
        draft = dict(explanation, text='另外一条待终验的结论')
        reply, = project(draft, explanation)['messages']
        self.assertEqual((reply['text'], reply['images'], reply['phase']), (explanation['text'], images, 'commentary'))
        self.assertTrue(reply['asks_question'])
        self.assertNotEqual(project(ordinary_tool)['revision'], held['revision'])
        self.assertEqual(project(dict(explanation, text='<tower-delegate to="coder">派单</tower-delegate>'))['messages'], [])

        pending.resolve(worker_sid, 'question', question['id'], {'answers': {'q': '继续'}})
        self.assertEqual(project(explanation)['messages'], [])
        self.board.sessions[worker_sid]['desktop_awaiting_question'] = True
        self.assertTrue(project(explanation)['messages'][0]['asks_question'])

        teams.update_team_state(sid, hold_coordinator_draft=False)
        reply, = project(explanation)['messages']
        self.assertTrue(reply['asks_question'])
        self.assertEqual(reply['phase'], 'final_answer')

    def test_split_live_question_explanation_survives_draft_hold(self):
        sid = 'team-split-question'
        worker_sid = 'worker-split-question'
        cfg = teams.daily_dev_preset()
        self.board.sessions[sid] = {'provider': 'codex', 'status': 'running', 'is_team_root': True}
        self.board.sessions[worker_sid] = {'provider': 'antigravity', 'status': 'running'}
        teams.enable_team_session(sid, cfg, virtual_root=True)
        teams.update_team_state(sid, status='running', active_worker_sid=worker_sid,
                                active_role_id=teams.coordinator_role_id(cfg), hold_coordinator_draft=True)
        explanation = {
            'role': 'assistant', 'phase': 'final_answer', 'text': '后台总结的三次超时均已恢复。',
            'images': [{'url': '/fixture.png'}],
        }
        draft = {'role': 'assistant', 'phase': 'final_answer', 'text': '尚未终验的结单草稿'}
        question_tool = {
            'role': 'assistant', 'phase': 'commentary', 'text': '调用 `ask_question`：如何继续？',
            'tool_steps': [{'kind': 'question', 'name': 'ask_question'}],
        }
        read_tool = {
            'role': 'assistant', 'phase': 'commentary', 'text': '调用 `view_file`：查看记录',
            'tool_steps': [{'kind': 'read', 'name': 'view_file'}],
        }

        def project(*messages):
            with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value={'messages': messages}):
                return team_orchestrator.read_team_transcript(self.board, sid)['messages']

        def assert_explanation(message):
            self.assertEqual(message['text'], explanation['text'])
            self.assertEqual(message['images'], explanation['images'])
            self.assertEqual(message['phase'], 'commentary')
            self.assertIs(message.get('asks_question'), True)

        with self.subTest('split question tool'):
            reply, tool = project(explanation, question_tool)
            assert_explanation(reply)
            self.assertEqual(tool['tool_steps'], question_tool['tool_steps'])
            self.assertEqual(explanation['phase'], 'final_answer')

        with self.subTest('two drafts without a question'):
            self.assertEqual(project(dict(draft, text='较早的草稿'), draft), [])
            tool, = project(draft, read_tool)
            self.assertNotIn('asks_question', tool)

        with self.subTest('an unrelated draft precedes the explanation and question tools'):
            reply, _, _ = project(draft, explanation, read_tool, question_tool)
            assert_explanation(reply)

        with self.subTest('a delegation separates a draft from the question tool'):
            delegation = dict(draft, text='<tower-delegate to="coder">核对记录</tower-delegate>')
            tool, = project(draft, delegation, question_tool)
            self.assertEqual(tool['tool_steps'], question_tool['tool_steps'])

        with self.subTest('pending question after an ordinary tool'):
            team_orchestrator.antigravity_waits(self.board).open(worker_sid, 'question', 60)
            reply, tool = project(draft, explanation, read_tool)
            assert_explanation(reply)
            self.assertEqual(tool['tool_steps'], read_tool['tool_steps'])

    def test_parallel_role_replies_persist_duration_without_token_usage(self):
        sid = 'parallel-role-durations'
        self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                    'cwd': str(self.workspace), 'status': 'completed'}
        teams.enable_team_session(sid, teams.daily_dev_preset())
        worker_ready = Barrier(2, timeout=3)

        def worker(role, prompt, instruction):
            if role['id'] in {'reviewer', 'researcher'}:
                worker_ready.wait()
                return (f"{role['id']} 已核对", None)
            if '执行反馈' in instruction:
                return ('已汇总两份回执。', None)
            return ('<tower-delegate to="researcher">核对资料</tower-delegate>'
                    '<tower-delegate to="reviewer">核对实现</tower-delegate>', None)

        team_orchestrator.start_team_turn(self.board, sid, prompt='并行核对资料和实现', worker_executor=worker)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        replies = [msg for msg in team_orchestrator.read_team_transcript(self.board, sid)['messages']
                   if msg.get('team_meta', {}).get('kind') == 'role_reply'
                   and msg['team_meta'].get('parallel_batch_id') is not None]
        self.assertEqual({msg['team_meta']['role_id'] for msg in replies}, {'researcher', 'reviewer'})
        for reply in replies:
            duration = reply['turn_metrics']['duration_ms']
            self.assertIs(type(duration), int)
            self.assertGreaterEqual(duration, 0)
            self.assertEqual(reply['team_meta']['turn_metrics']['duration_ms'], duration)

    def test_closing_turn_recovers_direct_role_receipts_since_pass_or_acceptance(self):
        for count, cutoff in ((2, 'PASS'), (7, 'ACCEPTED')):
            with self.subTest(count=count, cutoff=cutoff):
                sid = f'gate-earlier-receipts-{count}'
                self.board.sessions[sid] = {'session_id': sid, 'provider': 'antigravity',
                                            'cwd': str(self.workspace), 'status': 'completed'}
                teams.enable_team_session(sid, teams.daily_dev_preset())
                teams.append_ledger_entry(sid, 'user', '执行并验收全部回测')
                teams.append_ledger_entry(sid, 'role_reply', '以前的回执', role_id='ops')
                teams.append_ledger_entry(sid, 'gate', '此前核对结束', meta={'gate_verdict': cutoff})
                teams.append_ledger_entry(sid, 'role_reply', '这是主控说明', role_id='lead')
                produced = []

                def worker(role, prompt, instruction):
                    if role['id'] == 'lead':
                        return ('已整理验证回执，待核销总目标。', None)
                    reply = f"{role['id']} 原始回执：第 {len(produced)} 组"
                    produced.append((role['id'], reply))
                    return (reply, None)

                with patch.object(final_gate, 'evaluate', return_value={
                    'verdict': 'PASS', 'summary': '回执已审查', 'hard_issues': [], 'advisory_notes': [],
                }) as evaluate:
                    for n in range(count):
                        mention = 'ops' if n % 2 else 'qa'
                        team_orchestrator.start_team_turn(self.board, sid, prompt=f'@{mention} 继续', worker_executor=worker)
                        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                    team_orchestrator.start_team_turn(
                        self.board, sid, prompt='@lead 回测过没？',
                        worker_executor=lambda *args: ('记录中有待核对的回执。', None),
                    )
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                    evaluate.assert_not_called()
                    team_orchestrator.start_team_turn(self.board, sid, prompt='请按已有回执结单', worker_executor=worker)
                    self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
                    evaluate.assert_called_once()
                    self.assertEqual(evaluate.call_args.args[0]['gate_tier'], 'light')
                    receipts = evaluate.call_args.kwargs['receipts']
                self.assertEqual([role for role, _ in produced], ['ops' if n % 2 else 'qa' for n in range(count)])
                self.assertEqual([(row['role'], row['reply']) for row in receipts], produced)
                self.assertEqual({row['phase'] for row in receipts}, {'prior_turn'})

    def test_interrupt_clears_stale_gate_without_an_active_run(self):
        sid = 'gate-stale-interrupt'
        teams.enable_team_session(sid, teams.daily_dev_preset())
        teams.update_team_state(
            sid, status='running', active_role_id='__final_gate__', active_role_name='终验门禁',
            active_role_host='codex', phase_label='终验核对中', hold_coordinator_draft=True,
            final_gate_state={'status': 'running'},
        )
        self.assertTrue(team_orchestrator.interrupt_team_session(self.board, sid)['ok'])
        state = teams.get_team_session(sid)['state']
        self.assertEqual(state['status'], 'stopped')
        for name in ('active_role_name', 'active_role_host', 'phase_label', 'final_gate_state'):
            self.assertIsNone(state[name])
        self.assertFalse(state['hold_coordinator_draft'])

    def test_continue_checkpoint_requires_the_antigravity_sidecar_for_model_override(self):
        sid = 'native-sidecar-checkpoint'
        self.board.sessions[sid] = {'session_id': sid}
        teams.enable_team_session(sid, teams.daily_dev_preset())
        teams.update_team_state(sid, status='paused_checkpoint', checkpoint={
            'kind': 'harness_unavailable', 'checkpoint_id': 'requires-bridge',
            'blocked_host': 'antigravity', 'requires_sidecar': True, 'can_fallback_cli': True,
        })
        handler = SimpleNamespace(server=self.board, read_browser_json=Mock(return_value={
            'action': 'continue_checkpoint', 'checkpoint_id': 'requires-bridge', 'harness_override': 'app',
        }), send_json=Mock())
        for connected in (False, True):
            with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(
                True, 'ready', {'direct': True, 'sidecar': connected, 'sidecar_send_model': False},
            )), patch.object(team_orchestrator, 'start_team_turn') as start:
                web_handler.Handler.handle_session_team_action(handler, sid)
                start.assert_not_called()
                status, response = handler.send_json.call_args.args
                self.assertEqual(status, 409)
                self.assertIn('已连接' if connected else '未连接', response['error'])
                self.assertIn('不支持续写切模型' if connected else 'SessionBoard App Bridge', response['error'])
                self.assertIn('本轮改用命令行通道继续', response['error'])

    def test_continue_checkpoint_validates_stage_budget_bypass_and_forwards_boolean(self):
        sid = 'stage-budget-checkpoint-api'
        self.board.sessions[sid] = {'session_id': sid}
        teams.enable_team_session(sid, teams.daily_dev_preset())
        teams.update_team_state(sid, status='paused_checkpoint', checkpoint={
            'kind': 'hop_limit_guard', 'hop_limit_kind': 'stage_budget', 'checkpoint_id': 'stage-budget',
        })
        payload = {'action': 'continue_checkpoint', 'checkpoint_id': 'stage-budget'}
        for fields, expected in (({}, False), ({'bypass_stage_budget': False}, False), ({'bypass_stage_budget': True}, True)):
            with self.subTest(fields=fields), patch.object(team_orchestrator, 'start_team_turn', return_value='req') as start:
                handler = SimpleNamespace(server=self.board, read_browser_json=Mock(return_value=dict(payload, **fields)),
                                          send_json=Mock())
                web_handler.Handler.handle_session_team_action(handler, sid)
                self.assertEqual(handler.send_json.call_args.args[0], 202)
                start.assert_called_once_with(self.board, sid, prompt='', resume_checkpoint=True,
                                              expected_checkpoint_id='stage-budget', harness_override=None,
                                              bypass_stage_budget=expected)
        for invalid in (None, 'true', 1, [], {}):
            with self.subTest(invalid=invalid), patch.object(team_orchestrator, 'start_team_turn') as start:
                handler = SimpleNamespace(server=self.board, send_json=Mock(), read_browser_json=Mock(
                    return_value=dict(payload, bypass_stage_budget=invalid),
                ))
                web_handler.Handler.handle_session_team_action(handler, sid)
                self.assertEqual(handler.send_json.call_args.args[0], 400)
                start.assert_not_called()

    def test_acceptance_api_manual_actions_ignore_supplied_status(self):
        sid = 'acceptance-api'
        self.board.sessions[sid] = {'session_id': sid}
        teams.enable_team_session(sid, teams.daily_dev_preset())
        handler = SimpleNamespace(server=self.board, read_browser_json=Mock(), send_json=Mock())

        def action(name, **payload):
            handler.read_browser_json.return_value = dict(action=name, **payload)
            web_handler.Handler.handle_session_team_action(handler, sid)
            status, response = handler.send_json.call_args.args
            self.assertEqual(status, 200, response)
            return response['team']['acceptance_items']

        added, = action('acceptance_add', text='真机回测必须小于30秒', status='passed', source='lead')
        self.assertEqual((added['status'], added['source']), ('pending', 'user'))
        key = added['item_key']
        waived, = action('acceptance_waive', item_key=key, reason='用户确认豁免')
        self.assertEqual((waived['status'], waived['evidence']), ('waived', '用户确认豁免'))
        reopened, = action('acceptance_reopen', item_key=key)
        self.assertEqual((reopened['status'], reopened['evidence']), ('pending', ''))
        self.assertEqual(action('acceptance_delete', item_key=key), [])

    def test_daily_dev_preset_and_optional_reviewer_toggle(self):
        daily = teams.validate_team_config(teams.daily_dev_preset())
        self.assertEqual(daily['id'], 'daily-dev')
        self.assertEqual(daily['name'], '日常开发')
        by_id = {r['id']: r for r in daily['roles']}
        self.assertEqual(by_id['lead']['model'], 'gemini-4-neon-xhigh')
        self.assertEqual(list(by_id), ['lead', 'researcher', 'coder', 'ops', 'qa', 'operator', 'reviewer'])
        self.assertEqual(daily['max_role_cycles'], 3)
        self.assertEqual(daily['final_gate'], teams.DEFAULT_FINAL_GATE)
        self.assertEqual(by_id['coder']['model'], 'gpt-6.2-sol')
        self.assertEqual(by_id['reviewer']['model'], 'gemini-4-neon-high')
        self.assertEqual(by_id['reviewer']['effort'], 'high')
        self.assertEqual(by_id['reviewer']['harness'], 'auto')
        self.assertTrue(by_id['reviewer']['optional'])
        self.assertTrue(by_id['reviewer']['enabled'])
        by_id['reviewer']['enabled'] = False
        self.assertEqual(by_id['ops']['archive_mode'], 'read_only')
        self.assertEqual(by_id['qa']['archive_mode'], 'read_only')
        self.assertEqual(by_id['operator']['model'], 'gpt-6.1-terra')
        self.assertEqual(by_id['operator']['effort'], 'medium')
        self.assertEqual(by_id['operator']['harness'], 'app')

        # Disabled `@reviewer` is omitted from active roles and delegation prompt
        sid = 'cccccccc-1111-4222-8333-444444444444'
        teams.enable_team_session(sid, daily, data_dir=self.data)
        self.assertEqual([r['id'] for r in teams.active_roles(daily)], ['lead', 'researcher', 'coder', 'ops', 'qa', 'operator'])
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
        self.assertTrue(_wait_until(lambda: teams.public_session_info(sid_dyn, data_dir=self.data)['status'] == 'idle'))
        self.assertEqual(teams.public_session_info(sid_dyn, data_dir=self.data)['status'], 'idle')
        self.assertEqual(dyn_calls, ['lead', 'operator', 'lead'])

    def test_dynamic_delegation_pause_resumes_back_to_coordinator_and_dedups_checkpoint(self):
        """When a delegated sub-worker pauses on Plan A in dynamic mode, resuming must:
        1. Not stack duplicate checkpoint cards if retried while still unavailable.
        2. Run the resumed sub-worker AND any remaining sibling delegations.
        3. Automatically return all collected feedback back to the parent coordinator (`@lead`).
        """
        daily = teams.daily_dev_preset()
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
        observed_efforts = []
        models = patch.object(self.board, 'available_models', return_value=[
            {'id': 'gpt-6.1-terra', 'efforts': ['medium', 'high'], 'default_effort': 'medium'},
            {'id': 'gpt-6.2-sol', 'efforts': ['medium', 'high'], 'default_effort': 'high'},
        ])
        models.start()
        self.addCleanup(models.stop)

        def fake_exec(role, full_prompt, instruction_text):
            self.assertEqual(role['permission_mode'], 'read_only')
            self.assertIn('本轮为研发工作流只读阶段', full_prompt)
            calls.append((role['mention'], instruction_text))
            observed_efforts.append((role['mention'], role['effort']))
            wsid = f"ffffffff-2222-4333-8444-{len(calls):012d}"
            if role['mention'] == 'lead' and len(calls) == 1:
                return (
                    '先并行取证与代码盘点\n'
                    '<tower-delegate to="operator" effort="high">实机浏览器检查首页</tower-delegate>\n'
                    '<tower-delegate to="coder" effort="medium">盘点前端表格组件结构</tower-delegate>',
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

        original_request = 'workflow_readonly-checkpoint'
        team_orchestrator.start_team_turn(self.board, sid, prompt='请排查并优化页面',
                                          request_id=original_request, turn_read_only=True, worker_executor=fake_exec)
        self.assertTrue(_wait_until(lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'))
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual(team_orchestrator.reconcile_interrupted_team_sessions(self.board), 0)
        paused = teams.get_team_session(sid)['state']
        self.assertTrue(paused['turn_read_only'])
        self.assertTrue(paused['checkpoint']['turn_read_only'])
        self.assertEqual(paused['checkpoint']['workflow_turn_id'], original_request)
        self.assertEqual(paused['checkpoint']['effort_override'], 'high')
        self.assertEqual(paused['checkpoint']['dynamic_remaining_delegations'][0]['effort_override'], 'medium')
        cp_entries_1 = [e for e in teams.list_ledger_entries(sid, data_dir=self.data) if e['entry_kind'] == 'checkpoint']
        self.assertEqual(len(cp_entries_1), 1)
        pub_paused = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual(pub_paused['checkpoint'].get('dynamic_coordinator_role_id'), 'lead')
        self.assertEqual(len(pub_paused['checkpoint'].get('dynamic_remaining_delegations') or []), 1)

        # Retry while STILL disconnected -> must NOT append a duplicate checkpoint card!
        self.assertEqual(team_orchestrator.start_team_turn(
            self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_exec
        ), original_request)
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        self.assertEqual((teams.public_session_info(sid, data_dir=self.data) or {}).get('status'), 'paused_checkpoint')
        cp_entries_2 = [e for e in teams.list_ledger_entries(sid, data_dir=self.data) if e['entry_kind'] == 'checkpoint']
        self.assertEqual(len(cp_entries_2), 1)

        # Now connect desktop and resume -> must execute operator, then sibling coder, then return to lead!
        app_connected['ok'] = True
        self.assertEqual(team_orchestrator.start_team_turn(
            self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_exec
        ), original_request)
        self.assertTrue(_wait_until(lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'))
        self.assertEqual([c[0] for c in calls], ['lead', 'operator', 'operator', 'operator', 'coder', 'lead'])
        self.assertIn('实机浏览器检查完成', calls[-1][1])
        self.assertEqual([pair for pair in observed_efforts if pair[0] == 'operator'], [('operator', 'high')] * 3)
        self.assertIn(('coder', 'medium'), observed_efforts)
        self.assertIn('已盘点表格组件', calls[-1][1])
        ended = teams.get_team_session(sid)['state']
        self.assertFalse(ended['turn_read_only'])
        self.assertIsNone(ended['checkpoint'])
        self.assertIsNone(ended['turn_id'])

    def test_delegation_only_hops_forces_coordinator_summary(self):
        """Returning feedback still runs the coordinator after the last budgeted wave."""
        daily = dict(teams.daily_dev_preset())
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
        self.assertIn('非产出/返修波次预算已用尽', calls[-1][1])
        finished = teams.public_session_info(sid, data_dir=self.data)
        self.assertEqual((finished['hop_count'], finished['budget_hop_count']), (2, 2))

    def test_antigravity_team_worker_silent_hide_force_and_token_fallback(self):
        """1. `hide_background_conversation(..., force=True)` re-archives even when cached.
        2. `sync_antigravity_sessions` archives unarchived Antigravity team workers with `force=True`,
           never adds untracked worker_sid to `board.sessions`, and never archives `root_sid`.
        3. Team step falls back to `read_raw_host_transcript` for `turn_metrics.tokens` when `wtask` lacks usage.
        """
        from tatai.hosts.antigravity import app as agy_app
        from tatai.hosts.antigravity import watch as agy_watch
        import antigravity_sessions as agy_sess

        root_native = 'aaaa1111-2222-4333-8444-555566667777'
        worker_native = 'bbbb1111-2222-4333-8444-555566667777'
        root_sid = session_hosts.register('antigravity', root_native, str(self.workspace))
        worker_sid = session_hosts.register('antigravity', worker_native, str(self.workspace))

        # 1) force=True bypasses _ARCHIVED_BG_CONVERSATIONS cache
        with agy_app._bg_archive_lock:
            agy_app._ARCHIVED_BG_CONVERSATIONS[worker_native] = True
            agy_app._ARCHIVING_BG_INFLIGHT.pop(worker_native, None)
        self.addCleanup(lambda: agy_app._ARCHIVED_BG_CONVERSATIONS.pop(worker_native, None))
        class _Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with patch.object(agy_app, '_discover_all_daemon_hubs', return_value=[{'http_port': 60203, 'csrf_token': 'tok'}]) as hubs_mock, \
             patch('urllib.request.urlopen', return_value=_Resp()) as url_mock:
            # force=False hits cache -> no HTTP call
            self.assertTrue(agy_app.hide_background_conversation(worker_native, force=False))
            url_mock.assert_not_called()
            # force=True bypasses cache -> posts UpdateConversation
            self.assertTrue(agy_app.hide_background_conversation(worker_native, force=True))
            url_mock.assert_called_once()
            hubs_mock.assert_called_once()

        # 2) sync_antigravity_sessions archives unarchived team worker & keeps it out of board.sessions, never hides root
        daily = dict(teams.daily_dev_preset())
        coder = next(r for r in daily['roles'] if r['id'] == 'coder')
        coder.update(host='antigravity', model='gemini-4-neon-medium', harness='auto')
        teams.enable_team_session(root_sid, daily, data_dir=self.data)
        teams.bind_worker_session(root_sid, 'coder', worker_sid, 'antigravity', worker_native, data_dir=self.data)
        discovered = [
            {'native_session_id': root_native, 'title': '主会话', 'cwd': str(self.workspace), 'updated_at': 10.0, 'archived': False},
            {'native_session_id': worker_native, 'title': '[编码工程师] 子任务', 'cwd': str(self.workspace), 'updated_at': 11.0, 'archived': False},
        ]
        self.board.antigravity_transcripts = {}
        self.board.excluded_sessions = set()
        self.board.followups = {}
        with patch.object(agy_sess, 'discover_sessions', return_value=(discovered, set())), \
             patch.object(agy_sess, 'drain_unarchived_background_ids', return_value=[]), \
             patch.object(agy_watch, 'schedule_hide_background_conversation') as hide_mock:
            agy_watch.sync_antigravity_sessions(self.board)
        hide_mock.assert_called_once_with(worker_native, gemini_home=None, force=True)
        self.assertIn(root_sid, self.board.sessions)
        self.assertNotIn(worker_sid, self.board.sessions)

        # 3) _execute_team_step falls back to read_raw_host_transcript for tokens & hides Antigravity worker (not root)
        self.board.sessions[worker_sid] = {
            'session_id': worker_sid, 'provider': 'antigravity', 'native_session_id': worker_native,
            'is_team_worker': True, 'status': 'completed', 'updated_at': time.time(),
        }
        transcript_fallback = {
            'messages': [
                {'role': 'user', 'text': 'hi'},
                {'role': 'assistant', 'text': 'done', 'turn_metrics': {'tokens': 245000, 'input_tokens': 200000, 'output_tokens': 45000}},
            ]
        }
        def fake_exec(role, full_prompt, instruction_text):
            if role['mention'] == 'lead':
                return ('最终答复', root_sid)
            return ('编码完成', worker_sid)
        with patch.object(team_orchestrator, 'read_raw_host_transcript', return_value=transcript_fallback), \
             patch.object(team_orchestrator, 'schedule_hide_background_conversation') as orch_hide:
            team_orchestrator.start_team_turn(self.board, root_sid, prompt='@coder 请实现', worker_executor=fake_exec)
            self.assertTrue(_wait_until(lambda: (teams.public_session_info(root_sid, data_dir=self.data) or {}).get('status') == 'idle'))
        # Only worker_native is hidden, never root_native
        hidden_ids = [call.args[0] for call in orch_hide.call_args_list]
        self.assertIn(worker_native, hidden_ids)
        self.assertNotIn(root_native, hidden_ids)
        entries = [e for e in teams.list_ledger_entries(root_sid, data_dir=self.data) if e['entry_kind'] == 'role_reply']
        self.assertTrue(entries)
        coder_entry = next(e for e in entries if e['role_id'] == 'coder')
        self.assertEqual(coder_entry['meta']['turn_metrics']['tokens'], 245000)

    def test_rotated_workers_remain_hidden_and_persist_metadata_and_recover_from_transcript(self):
        from tatai.storage.migrate import sanitize_observed_metadata
        from tatai.storage.stores import read_observed_sessions, upsert_observed_sessions

        root_sid = '89d58c1d-af45-42b4-a3ef-8bb59a275ab9'
        w1 = '7bb95aec-ecdb-56f6-a822-7e3685a9fcd7'
        w2 = '0ae54168-db0c-5bea-81d2-a303b0e6cdc7'
        w3 = '865f6549-61ce-5663-a76d-eff151dcb3ac'
        cfg = teams.daily_dev_preset()
        teams.enable_team_session(root_sid, cfg, virtual_root=True, data_dir=self.data)

        # Rotate the same role (`researcher`) three times: old workers must remain permanently hidden.
        teams.bind_worker_session(root_sid, 'researcher', w1, 'antigravity', 'nat-1', data_dir=self.data)
        teams.bind_worker_session(root_sid, 'researcher', w2, 'antigravity', 'nat-2', data_dir=self.data)
        teams.bind_worker_session(root_sid, 'researcher', w3, 'antigravity', 'nat-3', data_dir=self.data)

        hidden = teams.all_hidden_worker_session_ids(data_dir=self.data)
        self.assertTrue({w1, w2, w3}.issubset(hidden))
        self.assertNotIn(root_sid, hidden)
        for wid in (w1, w2, w3):
            self.assertEqual(teams.root_for_worker_session(wid, data_dir=self.data), root_sid)

        # `is_team_worker` & `is_team_root` survive observed_sessions SQLite persistence.
        sanitized_worker = sanitize_observed_metadata({
            'session_id': w1, 'provider': 'antigravity', 'status': 'completed',
            'is_team_worker': True, 'created_by_board': True, 'updated_at': 100.0,
        })
        sanitized_root = sanitize_observed_metadata({
            'session_id': root_sid, 'provider': 'antigravity', 'status': 'completed',
            'is_team_root': True, 'created_by_board': True, 'updated_at': 100.0,
        })
        self.assertTrue(sanitized_worker.get('is_team_worker'))
        self.assertTrue(sanitized_root.get('is_team_root'))
        upsert_observed_sessions(self.data, [sanitized_worker, sanitized_root])
        restored = read_observed_sessions(self.data, restoring=True)
        self.assertTrue(restored[w1].get('is_team_worker'))
        self.assertTrue(restored[root_sid].get('is_team_root'))

        # Legacy leaked worker transcript (escaped JSONL line) recovers into `team_worker_history`,
        # while a root session referencing itself is never marked as a hidden worker.
        leaked_sid = '01a234f1-601d-71b0-8934-750e3b1477b3'
        leaked_file = Path(self.data) / 'leaked-worker.jsonl'
        policy_line = {
            'type': 'response_item',
            'payload': {
                'role': 'user',
                'content': [{
                    'type': 'input_text',
                    'text': (
                        '<tower-team-context>\n'
                        f'<tower-archive-policy>{{"v":1,"root_session_id":"{root_sid}","role_id":"coder"}}</tower-archive-policy>\n'
                        '</tower-team-context>\n\n任务正文'
                    ),
                }],
            },
        }
        leaked_file.write_text(json.dumps(policy_line, ensure_ascii=False) + '\n', encoding='utf-8')
        self.assertIsNone(teams.root_for_worker_session(leaked_sid, data_dir=self.data))
        recovered_root = teams.recover_worker_from_transcript_file(
            leaked_sid, 'codex', leaked_file, native_session_id=leaked_sid, data_dir=self.data,
        )
        self.assertEqual(recovered_root, root_sid)
        self.assertEqual(teams.root_for_worker_session(leaked_sid, data_dir=self.data), root_sid)
        self.assertIn(leaked_sid, teams.all_hidden_worker_session_ids(data_dir=self.data))
        self.assertIsNone(teams.recover_worker_from_transcript_file(
            root_sid, 'antigravity', leaked_file, native_session_id=root_sid, data_dir=self.data,
        ))
        self.assertNotIn(root_sid, teams.all_hidden_worker_session_ids(data_dir=self.data))

    def test_team_turn_without_user_entry_suppresses_synthetic_outbox(self):
        from tatai.core.outbox import build_session_outbox

        sid = '71797210-2b7a-5ef4-8f12-3f1c55237d28'
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': 'codex', 'status': 'completed',
            'cwd': str(self.workspace), 'updated_at': time.time(),
        }
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        release = Event()

        def fake_executor(*args):
            release.wait(timeout=5)
            return ('续跑完成', 'aaaaaaaa-bbbb-4ccc-8ddd-111111111111')

        try:
            req_id = team_orchestrator.start_team_turn(
                self.board, sid, prompt='继续处理发布回执', record_user_entry=False, worker_executor=fake_executor,
            )
            self.assertTrue(req_id.startswith('team_req_'))
            with self.board.lock:
                state = dict(self.board.followups[sid])
            self.assertEqual(state['status'], 'running')
            self.assertTrue(state['suppress_outbox'])
            self.assertFalse(state.get('internal_team_step'))
            self.assertFalse(any(entry['entry_kind'] == 'user' for entry in teams.list_ledger_entries(sid)))
            self.assertEqual(build_session_outbox(self.board, sid, state, messages=[]), [])
            state.pop('suppress_outbox')
            self.assertEqual([row['requestId'] for row in build_session_outbox(self.board, sid, state, messages=[])],
                             [req_id])
        finally:
            release.set()
        self.assertTrue(_wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))

    def test_internal_team_followups_excluded_from_outbox_and_sanitized_in_transcripts(self):
        from tatai.core.outbox import build_session_outbox

        root_sid = '71797210-2b7a-5ef4-8f12-3f1c55237d28'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'native_session_id': '0ace54b0-da62-4cac-b005-6c8aacb690ff',
            'title': 'tower建设', 'cwd': str(self.data), 'status': 'completed', 'updated_at': time.time(),
        }

        internal_feedback = (
            '<tower-team-context>\n'
            f'<tower-archive-policy>{{"v":1,"root_session_id":"{root_sid}","role_id":"lead","user_input":false}}</tower-archive-policy>\n'
            '协同编队：日常开发\n</tower-team-context>\n\n'
            '你委派的专职角色已完成执行，结果如下：\n\n[@ops 排障与回测员 执行反馈]\nCODESIGN=OK'
        )
        wrapped_human = (
            '<tower-team-context>\n'
            f'<tower-archive-policy>{{"v":1,"root_session_id":"{root_sid}","role_id":"lead"}}</tower-archive-policy>\n'
            '协同编队：日常开发\n</tower-team-context>\n\n'
            '我现在可以直接刷新页面预览之前的html，这个问题已经被解决了吗'
        )
        self.assertIsNone(teams.sanitize_team_user_message(internal_feedback))
        self.assertEqual(
            teams.sanitize_team_user_message(wrapped_human),
            '我现在可以直接刷新页面预览之前的html，这个问题已经被解决了吗',
        )

        # Outbox must ignore internal team orchestrator dispatches (both explicit flag and `team_<hex>` IDs)
        internal_state_flagged = {
            'status': 'running', 'internal_team_step': True,
            'client_request_id': 'req_anything', 'original_prompt': '你委派的专职角色已完成执行，结果如下：',
            'submitted_at': time.time(), 'updated_at': time.time(),
        }
        internal_state_prefix = {
            'status': 'running',
            'client_request_id': 'team_63f836bff1124121', 'original_prompt': '你委派的专职角色已完成执行，结果如下：',
            'submitted_at': time.time(), 'updated_at': time.time(),
        }
        real_user_state = {
            'status': 'running',
            'client_request_id': 'req_user_real_1', 'original_prompt': '真正的用户追问',
            'submitted_at': time.time(), 'updated_at': time.time(),
        }
        self.assertEqual(build_session_outbox(self.board, root_sid, internal_state_flagged, messages=[]), [])
        self.assertEqual(build_session_outbox(self.board, root_sid, internal_state_prefix, messages=[]), [])
        real_items = build_session_outbox(self.board, root_sid, real_user_state, messages=[])
        self.assertEqual(len(real_items), 1)
        self.assertEqual(real_items[0]['text'], '真正的用户追问')

        # Baseline import & transcript reading filter internal prompts while stripping wrappers from human prompts.
        teams.enable_team_session(
            root_sid, cfg,
            baseline_messages=[
                {'role': 'user', 'text': wrapped_human},
                {'role': 'user', 'text': internal_feedback},
                {'role': 'assistant', 'phase': 'final_answer', 'text': '已经解决并生效了。'},
            ],
            bind_worker_sid=root_sid, bind_provider='antigravity', bind_native_id='0ace54b0-da62-4cac-b005-6c8aacb690ff',
            data_dir=self.data,
        )
        # Also simulate an already-imported legacy dirty user entry directly in `team_ledger`.
        teams.append_ledger_entry(root_sid, 'user', internal_feedback, meta={'imported_baseline': True}, data_dir=self.data)
        tr = team_orchestrator.read_team_transcript(self.board, root_sid)
        user_texts = [m['text'] for m in tr['messages'] if m.get('role') == 'user']
        self.assertEqual(user_texts, ['我现在可以直接刷新页面预览之前的html，这个问题已经被解决了吗'])

    def test_team_transcript_marks_intermediate_hops_vs_final_replies(self):
        root_sid = '44444444-4444-4444-4444-444444444444'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self.board.sessions[root_sid] = {
            'session_id': root_sid, 'provider': 'antigravity', 'is_team_root': True,
            'title': '协作分层测试', 'cwd': str(self.data), 'status': 'completed', 'updated_at': time.time(),
        }
        teams.enable_team_session(root_sid, cfg, virtual_root=True, data_dir=self.data)

        # 1) Legacy ledger entries without explicit `is_intermediate` metadata
        teams.append_ledger_entry(root_sid, 'user', '认可，开始落地', data_dir=self.data)
        teams.append_ledger_entry(
            root_sid, 'role_reply',
            '收到，先派调研员摸底。\n<tower-delegate to="researcher">调研现状</tower-delegate>',
            role_id='lead', meta={'role_name': '主控架构师', 'mention': 'lead', 'host': 'antigravity'},
            data_dir=self.data,
        )
        teams.append_ledger_entry(
            root_sid, 'handoff', '调研现状', role_id='lead',
            meta={'from_mention': 'lead', 'to_mention': 'researcher'}, data_dir=self.data,
        )
        teams.append_ledger_entry(
            root_sid, 'role_reply', '调研完成，这是详细现状地图。',
            role_id='researcher', meta={'role_name': '仓库调研员', 'mention': 'researcher', 'host': 'antigravity'},
            data_dir=self.data,
        )
        teams.append_ledger_entry(
            root_sid, 'handoff', '子任务执行完毕，回传结果至主控 @lead 汇总推进', role_id='researcher',
            meta={'from_mention': 'researcher', 'to_mention': 'lead'}, data_dir=self.data,
        )
        teams.append_ledger_entry(
            root_sid, 'role_reply', '全部改造已落地并验收完成。',
            role_id='lead', meta={'role_name': '主控架构师', 'mention': 'lead', 'host': 'antigravity'},
            data_dir=self.data,
        )
        # 2) Direct @coder mention turn: sub-role reply is user-facing final output
        teams.append_ledger_entry(root_sid, 'user', '@coder 顺手改一下文案', data_dir=self.data)
        teams.append_ledger_entry(
            root_sid, 'role_reply', '文案已更新。',
            role_id='coder', meta={'role_name': '编码工程师', 'mention': 'coder', 'host': 'codex'},
            data_dir=self.data,
        )

        tr = team_orchestrator.read_team_transcript(self.board, root_sid)
        replies = [m for m in tr['messages'] if (m.get('team_meta') or {}).get('kind') == 'role_reply']
        self.assertEqual(len(replies), 4)
        self.assertTrue(replies[0]['team_meta']['is_intermediate'])
        self.assertEqual(replies[0]['team_meta'].get('delegated_to'), ['researcher'])
        self.assertTrue(replies[1]['team_meta']['is_intermediate'])
        self.assertFalse(replies[2]['team_meta']['is_intermediate'])
        self.assertFalse(replies[3]['team_meta']['is_intermediate'])


if __name__ == '__main__':
    unittest.main()
