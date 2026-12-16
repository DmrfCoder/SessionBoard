"""Exercise live team follow-ups with controlled coordinator and worker turns."""
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import mid_turn, probe_wait, team_orchestrator as orchestrator, teams
from tatai.core.board import Board
from tatai.web.handler import Handler
from tatai.web.handlers import worktree


SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6af'


class TeamMidTurnTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        data = Path(contexts.enter_context(tempfile.TemporaryDirectory()))
        contexts.enter_context(patch.multiple(
            paths, DATA_DIR=data, CREATED_THREADS_FILE=data / 'created-threads.json',
            ARCHIVED_FILE=data / 'archived.json', READ_MARKERS_FILE=data / 'read-markers.json',
            FOLLOWUP_REQUESTS_FILE=data / 'followup-requests.json',
        ))
        contexts.enter_context(patch.multiple(session_hosts, DATA_DIR=data, DB=data / 'session-hosts.sqlite3'))
        self.board = Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        self.audit = contexts.enter_context(patch.object(
            orchestrator, '_audit_closing_reply', return_value={'gate_verdict': 'PASS'},
        ))
        self.abort = contexts.enter_context(patch.object(orchestrator, '_abort_single_worker', return_value=False))
        self.board.sessions[SID] = {'session_id': SID, 'provider': 'codex', 'status': 'completed', 'is_team_root': True}
        self.cfg = teams.daily_dev_preset()
        self.cfg['final_gate'] = dict(self.cfg['final_gate'], enabled=True)
        self.cfg['roles'] = [role for role in self.cfg['roles'] if role['id'] in {'lead', 'researcher', 'qa'}]
        contexts.enter_context(patch.object(orchestrator, '_dispatch_next_team_followup'))
        contexts.enter_context(patch.object(worktree, 'dispatch_ready_worktree_auto_merges'))
        self.release = threading.Event()
        self.run_thread = None
        self.addCleanup(self.drain)

    def drain(self):
        self.release.set()
        if self.run_thread is not None:
            self.run_thread.join(5)
            self.assertFalse(self.run_thread.is_alive(), '编排线程未在测试目录清理前退出')

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            threading.Event().wait(0.01)
        self.fail('定向测试等待超过 5 秒')

    def wait_event(self, event):
        if not event.wait(5):
            raise RuntimeError('测试没有释放已挂起的回合')

    def start(self, executor):
        teams.enable_team_session(SID, self.cfg)
        orchestrator.start_team_turn(self.board, SID, prompt='执行现有任务', worker_executor=executor)
        name = f'team-orch-{SID[:8]}'
        self.run_thread = next((thread for thread in threading.enumerate() if thread.name == name), None)

    def entries(self, kind=None):
        return [entry for entry in teams.list_ledger_entries(SID) if kind is None or entry['entry_kind'] == kind]

    def mid_reply(self):
        return next((entry for entry in self.entries('role_reply') if entry['meta'].get('is_mid_turn_reply')), None)

    def capability(self):
        return orchestrator.team_mid_turn_capability(self.board, SID)

    def send(self, request_id='mid_followup', prompt='现在做到哪了？', **options):
        return orchestrator.send_team_mid_turn_followup(
            self.board, SID, {'request_id': request_id, 'prompt': prompt, 'clean_prompt': prompt}, **options,
        )

    def assert_completed(self):
        self.wait_for(lambda: not orchestrator.is_team_run_active(SID))
        state = teams.get_team_session(SID)['state']
        self.assertEqual(state['last_turn_outcome'], 'completed', state.get('last_error'))
        self.assertEqual(state['active_roles'], [])
        self.audit.assert_called_once()
        self.assertFalse(self.capability())

    def start_with_busy_coordinator(self, draft, followup, resume):
        running = threading.Event()

        def worker(_role, _prompt, instruction, *, on_worker_bound=None):
            if instruction == '执行现有任务':
                on_worker_bound('coordinator')
                running.set()
                self.wait_event(self.release)
                return draft, 'coordinator'
            return resume(instruction), 'coordinator'

        self.start(worker)
        self.assertTrue(running.wait(5))
        with (
            patch.object(mid_turn, 'single_session_supports_mid_turn_followup', return_value=True),
            patch.object(orchestrator, 'read_raw_host_transcript', return_value={'messages': []}),
        ):
            result = self.send(prompt=followup, inject=Mock(return_value={'ok': True}))
        self.assertEqual(result['mode'], 'inject_coordinator')
        self.release.set()

    def test_mid_turn_progress_requires_every_prompt_to_be_a_progress_query(self):
        roles = self.cfg['roles']
        queries = ['咋样了，任务在正常跑吗', '现在做到哪了？', '任务跑完了吗', '还在跑吗', 'status?',
                   '任务进展如何了，为啥这么久了还没收敛']
        for query in queries:
            with self.subTest(query=query):
                self.assertTrue(orchestrator._is_mid_turn_progress_query([f' @lead {query} ', ''], roles))
        for control in ('按方案B直接改', '先停掉别跑了', '直接按现有结果结单', '你用的是什么模型？',
                        '进度怎样，按方案B直接改', '请取消当前任务，进度怎样？',
                        '任务进展如何了，请尽快收敛', '进度如何，请继续执行', '进度如何，直接验收'):
            with self.subTest(control=control):
                self.assertFalse(orchestrator._is_mid_turn_progress_query([control], roles))
                self.assertFalse(orchestrator._is_mid_turn_progress_query([*queries, control], roles))
        self.assertFalse(orchestrator._is_mid_turn_progress_query([' '], roles))

    def test_busy_progress_reply_is_published_before_unaudited_resume(self):
        draft = 'Phase 1 已完成，Phase 2 正在运行中。'
        resumed = threading.Event()
        allow_completion = threading.Event()
        self.addCleanup(allow_completion.set)

        def resume(instruction):
            self.assertIn('阶段进度回复已展示给用户', instruction)
            self.assertIn('请继续推进剩余工作', instruction)
            resumed.set()
            self.wait_event(allow_completion)
            return '任务已全部完成并验收通过'

        self.start_with_busy_coordinator(draft, '咋样了，任务在正常跑吗', resume)
        self.assertTrue(resumed.wait(5))
        self.assertEqual(self.mid_reply()['text'], draft)
        self.assertFalse(self.mid_reply()['meta']['is_intermediate'])
        self.assertTrue(orchestrator.is_team_run_active(SID))
        self.assertEqual(teams.get_team_session(SID)['state']['budget_hop_count'], 0)
        self.audit.assert_not_called()
        self.assertFalse(self.entries('gate'))
        allow_completion.set()
        self.assert_completed()
        self.assertEqual(self.audit.call_args.args[4]['clean_reply'], '任务已全部完成并验收通过')

    def test_busy_progress_injection_is_published_with_probe_before_retry(self):
        progress = '已核对首轮结果，剩余两组样本。'
        invalid = '<tower-probe expect="changed">printf ready</tower-probe>'
        valid = '<tower-probe expect="nonempty">printf ready</tower-probe>'
        retry = '探针参数已修正。'
        final = '所有样本已复核。'

        def resume(instruction):
            if '探针已退回' in instruction:
                return f'{retry}\n{valid}'
            self.assertIn('命中唤醒条件', instruction)
            return final

        with patch.object(probe_wait, 'run_probe_wait', return_value={'status': 'matched'}) as probe:
            self.start_with_busy_coordinator(f'{progress}\n{invalid}', '任务进展如何了，为啥这么久了还没收敛', resume)
            self.assert_completed()
        probe.assert_called_once()
        replies = self.entries('role_reply')
        self.assertEqual([entry['text'] for entry in replies], [f'{progress}\n{invalid}', f'{retry}\n{valid}', final])
        self.assertEqual([entry['meta']['is_intermediate'] for entry in replies], [False, True, False])
        self.assertEqual([entry for entry in replies if entry['meta'].get('is_mid_turn_reply')], [replies[0]])

    def test_rejected_progress_reply_is_published_only_for_the_injected_step(self):
        draft = '已核对首轮结果，下一步会复核剩余样本。'
        next_draft = '剩余样本尚未完成复核。'
        final = '已完成所有样本复核。'
        self.audit.side_effect = [{'gate_verdict': 'REJECT'}, {'gate_verdict': 'REJECT'}, {'gate_verdict': 'PASS'}]
        instructions = []

        def resume(instruction):
            instructions.append(instruction)
            return next_draft if len(instructions) == 1 else final

        self.start_with_busy_coordinator(draft, '还在跑吗', resume)
        self.drain()
        self.assertEqual(teams.get_team_session(SID)['state']['last_turn_outcome'], 'completed')
        self.assertEqual([call.args[4]['clean_reply'] for call in self.audit.call_args_list], [draft, next_draft, final])
        self.assertEqual([entry['text'] for entry in self.entries('role_reply')], [draft, final])
        self.assertEqual(self.mid_reply()['text'], draft)
        self.assertFalse(self.mid_reply()['meta']['is_intermediate'])
        self.assertIn('阶段回复已展示给用户', instructions[0])
        self.assertIn('草稿已暂扣', instructions[1])

    def test_non_progress_injection_keeps_rejected_draft_held(self):
        draft = '方案 B 正在执行，首批结果已核对。'
        final = '方案 B 已全部执行并通过验收。'
        self.audit.side_effect = [{'gate_verdict': 'REJECT'}, {'gate_verdict': 'PASS'}]

        def resume(instruction):
            self.assertIn('草稿已暂扣', instruction)
            return final

        self.start_with_busy_coordinator(draft, '按方案B直接改', resume)
        self.drain()
        self.assertEqual(teams.get_team_session(SID)['state']['last_turn_outcome'], 'completed')
        self.assertEqual([call.args[4]['clean_reply'] for call in self.audit.call_args_list], [draft, final])
        self.assertEqual([entry['text'] for entry in self.entries('role_reply')], [final])
        self.assertIsNone(self.mid_reply())

    def test_wakes_coordinator_and_preserves_worker_slot_until_real_close(self):
        worker_started = threading.Event()
        coordinator_called = threading.Event()
        allow_coordinator_reply = threading.Event()
        self.addCleanup(allow_coordinator_reply.set)

        def worker(role, _prompt, instruction, *, cancel_event=None, on_worker_bound=None):
            if role['id'] == 'researcher':
                on_worker_bound('research-worker')
                worker_started.set()
                self.wait_event(self.release)
                self.assertFalse(cancel_event.is_set())
                return '子任务正常完成', 'research-worker'
            if instruction == '执行现有任务':
                return '<tower-delegate to="researcher" slice="scan">检查现状</tower-delegate>', 'coordinator'
            if '用户最新中途追问' in instruction:
                self.assertIn('@researcher 切片 scan', instruction)
                self.assertIn('检查现状', instruction)
                self.assertIn('已运行', instruction)
                self.assertIn('现在做到哪了？', instruction)
                coordinator_called.set()
                self.wait_event(allow_coordinator_reply)
                return '已经派单，正在检查。', 'coordinator'
            self.assertIn('子任务正常完成', instruction)
            return '整轮完成', 'coordinator'

        self.start(worker)
        self.assertTrue(worker_started.wait(5))
        self.wait_for(self.capability)
        root_request = self.board.followups[SID]['client_request_id']
        result = self.send()
        self.assertEqual(result, {
            'ok': True, 'mid_turn': True, 'mode': 'wake_coordinator', 'request_id': 'mid_followup',
        })
        self.assertTrue(coordinator_called.wait(5))
        state = teams.get_team_session(SID)['state']
        self.assertEqual({slot['role_id'] for slot in state['active_roles']}, {'lead', 'researcher'})
        self.assertEqual(self.send(), result)
        self.assertEqual(self.board.followups[SID]['client_request_id'], root_request)
        self.assertEqual(followup_outbox.request_status(SID, 'mid_followup'), {'status': 'delivered', 'landed': True})
        self.assertEqual([entry['text'] for entry in self.entries('user')], ['执行现有任务', '现在做到哪了？'])
        allow_coordinator_reply.set()
        self.assertFalse(self.wait_for(self.mid_reply)['meta']['is_intermediate'])
        self.assertTrue(orchestrator.is_team_run_active(SID))
        self.assertEqual([slot['role_id'] for slot in teams.get_team_session(SID)['state']['active_roles']], ['researcher'])
        self.audit.assert_not_called()
        self.abort.assert_not_called()
        self.release.set()
        self.assert_completed()

    def test_single_worker_finishes_before_coordinator_mid_turn_reply(self):
        worker_started = threading.Event()
        coordinator_started = threading.Event()
        allow_coordinator_reply = threading.Event()
        self.addCleanup(allow_coordinator_reply.set)

        def worker(role, _prompt, instruction, *, cancel_event=None, on_worker_bound=None):
            if role['id'] == 'researcher':
                on_worker_bound('research-worker')
                worker_started.set()
                self.wait_event(self.release)
                return '子任务已完成', 'research-worker'
            if instruction == '执行现有任务':
                return '<tower-delegate to="researcher">检查现状</tower-delegate>', 'coordinator'
            if '用户最新中途追问' in instruction:
                coordinator_started.set()
                self.wait_event(allow_coordinator_reply)
                return '已同步进度', 'coordinator'
            self.assertIn('子任务已完成', instruction)
            return '整轮完成', 'coordinator'

        self.start(worker)
        self.assertTrue(worker_started.wait(5))
        self.wait_for(self.capability)
        self.send()
        self.assertTrue(coordinator_started.wait(5))
        ctx = orchestrator._active_run(SID)
        future = ctx.subtasks[0].future
        state = teams.get_team_session(SID)['state']
        coordinator_slot = next(slot for slot in state['active_roles'] if slot.get('slot_id') == 'mid-turn:lead')

        self.release.set()
        future.result(timeout=5)
        state = teams.get_team_session(SID)['state']
        self.assertEqual(state['active_roles'], [coordinator_slot])
        self.assertIsNone(self.mid_reply())

        allow_coordinator_reply.set()
        self.assert_completed()
        self.assertEqual(self.mid_reply()['text'], '已同步进度')

    def test_cancel_one_slice_leaves_sibling_running(self):
        started = {role_id: threading.Event() for role_id in ('researcher', 'qa')}
        canceled = threading.Event()

        def worker(role, _prompt, instruction, *, cancel_event=None, on_worker_bound=None):
            rid = role['id']
            if rid != 'lead':
                on_worker_bound(f'{rid}-worker')
                started[rid].set()
                if rid == 'researcher':
                    self.wait_event(cancel_event)
                    canceled.set()
                    return '取消后的迟到回执', f'{rid}-worker'
                self.wait_event(self.release)
                self.assertFalse(cancel_event.is_set())
                return '兄弟任务正常完成', f'{rid}-worker'
            if instruction == '执行现有任务':
                return (
                    '<tower-delegate to="researcher" slice="first">第一个任务</tower-delegate>'
                    '<tower-delegate to="qa" slice="second">第二个任务</tower-delegate>',
                    'coordinator',
                )
            if '用户最新中途追问' in instruction:
                return '已调整。<tower-cancel-task slice="first">改方向</tower-cancel-task>', 'coordinator'
            self.assertIn('改方向', instruction)
            self.assertIn('兄弟任务正常完成', instruction)
            return '整轮完成', 'coordinator'

        self.start(worker)
        for event in started.values():
            self.assertTrue(event.wait(5))
        self.wait_for(self.capability)
        self.send()
        self.assertTrue(canceled.wait(5))
        cancel_entry = self.wait_for(lambda: next(
            (entry for entry in self.entries('system') if entry['meta'].get('kind') == 'subtask_canceled'), None,
        ))
        self.assertEqual(cancel_entry['meta']['target_role_id'], 'researcher')
        self.assertEqual(self.mid_reply()['text'], '已调整。')
        def resumed_checkpoint():
            checkpoint = teams.get_team_session(SID)['state']['inflight_checkpoint']
            return checkpoint if checkpoint['dynamic_resume_role_id'] == 'qa' else None

        checkpoint = self.wait_for(resumed_checkpoint)
        self.assertEqual(checkpoint['dynamic_remaining_delegations'], [])
        self.assertIn('改方向', checkpoint['dynamic_feedback_blocks'][-1])
        self.abort.assert_called_once_with(self.board, 'researcher-worker')
        self.audit.assert_not_called()
        self.release.set()
        self.assert_completed()
        self.assertNotIn('取消后的迟到回执', [entry['text'] for entry in self.entries('role_reply')])

    def test_cancel_all_and_dispatch_replacement_before_closing(self):
        started = {role_id: threading.Event() for role_id in ('researcher', 'qa')}
        replaced = threading.Event()

        def worker(role, _prompt, instruction, *, cancel_event=None, on_worker_bound=None):
            rid = role['id']
            if rid != 'lead':
                if instruction == '重派验证':
                    replaced.set()
                    return '替代任务已完成', 'replacement'
                on_worker_bound(f'{rid}-worker')
                started[rid].set()
                self.wait_event(cancel_event)
                return '旧任务', f'{rid}-worker'
            if instruction == '执行现有任务':
                return (
                    '<tower-delegate to="researcher">旧调研</tower-delegate>'
                    '<tower-delegate to="qa">旧验证</tower-delegate>',
                    'coordinator',
                )
            if '用户最新中途追问' in instruction:
                return (
                    '准备改派。<tower-cancel-task target="all" reason="目标变化" />'
                    '<tower-delegate to="qa">重派验证</tower-delegate>', 'coordinator',
                )
            self.assertEqual(instruction.count('已由主控取消'), 2)
            self.assertIn('替代任务已完成', instruction)
            return '整轮完成', 'coordinator'

        self.start(worker)
        for event in started.values():
            self.assertTrue(event.wait(5))
        self.wait_for(self.capability)
        self.send()
        self.assertTrue(replaced.wait(5))
        self.assert_completed()
        self.assertEqual({call.args[1] for call in self.abort.call_args_list}, {'researcher-worker', 'qa-worker'})
        self.assertFalse(self.mid_reply()['meta']['is_intermediate'])
        self.assertEqual(self.mid_reply()['meta']['delegated_to'], ['qa'])

    def test_busy_coordinator_uses_its_host_capability_and_final_gate_rejects(self):
        running = threading.Event()
        auditing = threading.Event()
        seal_gate = threading.Event()
        self.addCleanup(seal_gate.set)

        def worker(role, _prompt, _instruction, *, on_worker_bound=None):
            self.assertEqual(role['id'], 'lead')
            on_worker_bound('coordinator')
            running.set()
            self.wait_event(self.release)
            return '主控完成', 'coordinator'

        def audit(*_args, **_kwargs):
            auditing.set()
            self.wait_event(seal_gate)
            return {'gate_verdict': 'PASS'}

        self.audit.side_effect = audit
        inject = Mock(return_value={'ok': True})
        self.start(worker)
        self.assertTrue(running.wait(5))
        with patch.object(mid_turn, 'single_session_supports_mid_turn_followup', return_value=False) as supported:
            self.assertFalse(self.capability())
            with self.assertRaises(orchestrator.MidTurnUnsupportedError):
                self.send(inject=inject)
            self.assertEqual(len(self.entries('user')), 1)
            supported.return_value = True
            self.assertTrue(self.capability())
            with patch.object(orchestrator, 'read_raw_host_transcript', return_value={'messages': []}):
                result = self.send(inject=inject)
            self.assertEqual(result['mode'], 'inject_coordinator')
            self.assertEqual(inject.call_args.args[1], 'coordinator')
            self.assertTrue(self.entries('user')[-1]['meta']['mid_turn'])

            teams.update_team_state(SID, status='paused_checkpoint')
            self.assertFalse(self.capability())
            with self.assertRaises(orchestrator.MidTurnUnsupportedError):
                self.send('blocked_pause', inject=inject)
            teams.update_team_state(SID, status='running')
            self.release.set()
            self.assertTrue(auditing.wait(5))
            self.assertFalse(self.capability())
            with self.assertRaises(orchestrator.MidTurnUnsupportedError):
                self.send('blocked_gate', inject=inject)
        seal_gate.set()
        self.assert_completed()
        inject.assert_called_once()

    def test_pipeline_rejects_mid_turn_followup(self):
        self.cfg['mode'] = 'pipeline'
        started = threading.Event()

        def pipeline(*_args, **_kwargs):
            started.set()
            self.wait_event(self.release)
            return 'completed'

        with patch.object(orchestrator, '_run_pipeline_flow', side_effect=pipeline):
            self.start(None)
            self.assertTrue(started.wait(5))
            self.assertFalse(self.capability())
            with self.assertRaises(orchestrator.MidTurnUnsupportedError):
                self.send()
            self.drain()

    def test_guard_rejects_stale_assistant_reply_after_injection(self):
        guard = orchestrator._MidTurnInjectionGuard(baseline=2)
        old = {'role': 'assistant', 'text': '旧回复'}
        new = {'role': 'assistant', 'text': '收到新的追问'}
        turns = [
            {'messages': [{'role': 'user', 'text': '旧问题'}, old]},
            {'messages': [{'role': 'user', 'text': '旧问题'}, old, {'role': 'user', 'text': '新追问'}, new]},
        ]

        def complete(_board, _sid, _stop_event, *, after_settle=None, **_kwargs):
            if after_settle:
                return after_settle()

        with (
            patch.object(orchestrator, 'read_raw_host_transcript', side_effect=turns),
            patch.object(orchestrator, '_await_worker_completion', side_effect=complete),
        ):
            reply = orchestrator._await_worker_reply(
                self.board, SID, 'coordinator', 0, threading.Event(), mid_turn_inject_guard=guard,
            )
        self.assertEqual(reply, '收到新的追问')
        self.assertTrue(guard.closed)

    def test_cancel_target_aliases(self):
        role = {'id': 'researcher', 'mention': 'research'}
        subtask = orchestrator._SubtaskHandle('researcher#1', role, '检查', 'bench')
        text = (
            f'<tower-cancel-task target="{subtask.task_id}" reason="更换 > 需求" />'
            '<tower-cancel-task slot="researcher#1">切换</tower-cancel-task>'
            '<tower-cancel-task role="@Research" /><tower-cancel-task slice="bench" />'
            '<tower-cancel-task target="all" /><tower-cancel-task target="other" />'
        )
        directives = orchestrator._parse_cancel_tasks(text)
        self.assertEqual([subtask.matches(target, selector) for selector, target, _ in directives],
                         [True, True, True, True, True, False])
        self.assertEqual([reason for _, _, reason in directives[:2]], ['更换 > 需求', '切换'])
