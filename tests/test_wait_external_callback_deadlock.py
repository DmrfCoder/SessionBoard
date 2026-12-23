from pathlib import Path
import sys
import tempfile
import unittest
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import team_orchestrator, teams, worktree_guard, worktree_integrator


class WaitExternalCallbackDeadlockTests(unittest.TestCase):
    def setUp(self):
        self.worker_sid = 'worker-antigravity-1'
        self.root_sid = 'team-root-1'
        self.board = SimpleNamespace(
            lock=Lock(),
            sessions={self.worker_sid: {'status': 'completed', 'worker_status': 'completed', 'provider': 'antigravity'}},
            followups={},
            bump_event_seq=Mock(),
        )

    def test_deploy_callback_guidance_forbids_tower_wait(self):
        lines = worktree_guard.build_deploy_callback_guidance({'state': 'armed', 'batch_seq': 25})
        joined = '\n'.join(lines)
        self.assertIn('<tower-wait>', joined)
        self.assertIn('第 25 批', joined)

    def test_pending_deploy_callback_breaks_wait_immediately(self):
        wait_reply = '收到，等部署回执。\n\n<tower-wait>等待回执</tower-wait>'
        wait_outcome = {}
        record = {
            'session_id': self.root_sid,
            'meta': {
                'pending_post_deploy_continuation': {
                    'batch_id': 'batch-25',
                    'batch_seq': 25,
                    'session_id': self.root_sid,
                },
            },
        }
        with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value=(wait_reply, 1)), \
             patch('tatai.web.handlers.worktree.bound_worktree', return_value=record), \
             patch.object(teams, 'update_team_state') as update_state:
            result = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, Event(), wait_outcome=wait_outcome,
            )
        self.assertEqual(result, '收到，等部署回执。')
        self.assertNotIn('<tower-wait>', result)
        self.assertEqual(wait_outcome['external_callback']['kind'], 'deploy_callback')
        self.assertEqual(wait_outcome['external_callback']['state'], 'pending')
        self.assertEqual(wait_outcome['external_callback']['batch_seq'], 25)
        update_state.assert_not_called()

    def test_armed_deploy_callback_with_deploy_brief_breaks_wait_immediately(self):
        wait_reply = '第 25 批正在部署。\n<tower-wait>等待第 25 批主干部署回执送达后继续</tower-wait>'
        wait_outcome = {}
        record = {
            'session_id': self.root_sid,
            'managed_by_tower': 1,
            'host': 'team',
            'repo_root': '/repo',
            'worktree_path': '/wt',
            'meta': {
                'deploy_handoff': {
                    'integrator_session_id': 'int-1',
                    'batch_id': 'batch-25',
                    'batch_seq': 25,
                    'state': 'started',
                    'continuation_state': 'armed',
                    'request': {'source': 'auto_deploy_setting', 'mode': 'continue'},
                },
            },
        }
        with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value=(wait_reply, 1)), \
             patch('tatai.web.handlers.worktree.bound_worktree', return_value=record), \
             patch.object(teams, 'update_team_state') as update_state:
            result = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, Event(), wait_outcome=wait_outcome,
            )
        self.assertEqual(result, '第 25 批正在部署。')
        self.assertEqual(wait_outcome['external_callback']['kind'], 'deploy_callback')
        self.assertEqual(wait_outcome['external_callback']['state'], 'armed')
        update_state.assert_not_called()

    def test_mid_wait_deploy_completion_breaks_wait_loop(self):
        wait_reply = '等待后台结果。\n<tower-wait>等待回执</tower-wait>'
        wait_outcome = {}
        pending_cb = {
            'kind': 'deploy_callback',
            'state': 'pending',
            'batch_id': 'batch-25',
            'batch_seq': 25,
            'summary': '第 25 批主干部署回执已就绪',
        }
        # First call (pre-wait) returns None; second call (during poll) returns pending_cb.
        cb_calls = iter((None, pending_cb))
        stop = Event()
        clock_val = [100.0]

        def fake_monotonic():
            return clock_val[0]

        def advance_poll(_seconds):
            clock_val[0] += 2.0
            return False

        with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
             patch.object(team_orchestrator, '_pending_tower_external_callback', side_effect=lambda *a, **kw: next(cb_calls, pending_cb)), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', side_effect=[(wait_reply, 1), ('', 1), ('', 1)]), \
             patch.object(team_orchestrator.time, 'monotonic', side_effect=fake_monotonic), \
             patch.object(team_orchestrator.time, 'sleep', return_value=None), \
             patch.object(teams, 'update_team_state') as update_state, \
             patch.object(stop, 'wait', side_effect=advance_poll):
            result = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, stop, wait_outcome=wait_outcome,
            )
        self.assertEqual(result, '等待后台结果。')
        self.assertEqual(wait_outcome['external_callback'], pending_cb)
        update_state.assert_called_once()

    def test_pending_schedule_wakeup_breaks_wait_immediately(self):
        wait_reply = '等定时唤醒。\n<tower-wait>等待异步守望</tower-wait>'
        wait_outcome = {}
        running_runs = [
            {'run_id': 'srun_1', 'job_id': 'sched_1', 'target_session_id': self.root_sid, 'request_id': None},
        ]
        with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', return_value=(wait_reply, 1)), \
             patch('tatai.web.handlers.worktree.bound_worktree', return_value=None), \
             patch('tatai.core.schedule_store.list_running_runs', return_value=running_runs), \
             patch.object(teams, 'update_team_state') as update_state:
            result = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, Event(), wait_outcome=wait_outcome,
            )
        self.assertEqual(result, '等定时唤醒。')
        self.assertEqual(wait_outcome['external_callback']['kind'], 'schedule_wakeup')
        self.assertEqual(wait_outcome['external_callback']['state'], 'pending')
        update_state.assert_not_called()

    def test_normal_native_wait_still_waits_when_no_external_callback(self):
        wait_reply = '回测运行中。\n<tower-wait>等待本地命令回执</tower-wait>'
        final_reply = '本地命令回测已完成。'
        wait_outcome = {}
        replies = iter([(wait_reply, 1), ('', 1), (final_reply, 2)])
        stop = Event()

        with patch.object(team_orchestrator, '_worker_waiting_on_human', return_value=False), \
             patch.object(team_orchestrator, '_pending_tower_external_callback', return_value=None), \
             patch.object(team_orchestrator, '_extract_latest_assistant_reply', side_effect=lambda *a, **kw: next(replies)), \
             patch.object(team_orchestrator.time, 'sleep', return_value=None), \
             patch.object(teams, 'update_team_state') as update_state, \
             patch.object(stop, 'wait', return_value=False):
            result = team_orchestrator._await_worker_reply(
                self.board, self.root_sid, self.worker_sid, 0, stop, wait_outcome=wait_outcome,
            )
        self.assertEqual(result, final_reply)
        self.assertEqual(wait_outcome, {})
        update_state.assert_called_once_with(
            self.root_sid, active_task_brief='等待后台 · 等待本地命令回执', active_worker_baseline=1,
        )

    def test_role_prompt_forbids_wait_tag_for_tower_callbacks(self):
        cfg = teams.tiered_dev_preset()
        coord = next(r for r in cfg['roles'] if r['id'] == cfg['coordinator_role'])
        prompt, _ = teams.build_worker_prompt_with_delta(
            self.root_sid, cfg, coord, '继续推进', cursor_seq=0,
            allow_async_wait=True,
        )
        self.assertIn('部署自动回调', prompt)
        self.assertIn('定时/守望唤醒', prompt)
        self.assertIn('释放会话', prompt)

    def test_failed_callback_superseded_after_newer_human_turn_on_read_and_write(self):
        base_record = {
            'session_id': self.root_sid,
            'managed_by_tower': 1,
            'host': 'team',
            'repo_root': '/repo',
            'worktree_path': '/wt',
            'meta': {
                'last_human_turn_at': 100.0,
                'deploy_handoff': {
                    'integrator_session_id': 'int-1',
                    'batch_id': 'batch-25',
                    'batch_seq': 25,
                    'state': 'settled',
                    'continuation_state': 'failed',
                    'at': 150.0,
                    'request': {'source': 'auto_deploy_setting', 'mode': 'report'},
                },
                'deploy_callbacks': {
                    'batch-25': {
                        'batch_id': 'batch-25',
                        'batch_seq': 25,
                        'batch_state': 'settled',
                        'request_at': 120.0,
                        'mode': 'report',
                        'state': 'failed',
                        'reason': 'dispatch_error',
                        'handoff_turn_at': 100.0,
                        'updated_at': 200.0,
                    },
                },
                'deploy_terminal_notice': {
                    'batch_id': 'batch-25',
                    'batch_seq': 25,
                    'batch_state': 'settled',
                    'callback_state': 'failed',
                    'reason': 'dispatch_error',
                    'at': 200.0,
                },
            },
        }
        # Before a newer human turn, failed callback remains actionable.
        before = worktree_integrator.resolve_deploy_callback(base_record)
        self.assertEqual(before['state'], 'failed')
        self.assertEqual(before['reason'], 'dispatch_error')

        # After a newer human turn, read-time view automatically supersedes stale failure while keeping replay.
        base_record['meta']['last_human_turn_at'] = 250.0
        after_read = worktree_integrator.resolve_deploy_callback(base_record)
        self.assertEqual(after_read['state'], 'superseded')
        self.assertEqual(after_read['reason'], 'human_takeover')
        self.assertTrue(after_read['can_replay'])

        # Write-time helper durably supersedes failed callback and clears stale failed notice.
        updates = worktree_integrator.supersede_failed_callback_on_human_turn(base_record['meta'], at=250.0)
        self.assertEqual(updates['deploy_callbacks']['batch-25']['state'], 'superseded')
        self.assertEqual(updates['deploy_callbacks']['batch-25']['reason'], 'human_takeover')
        self.assertEqual(updates['deploy_handoff']['continuation_state'], 'superseded')
        self.assertIsNone(updates['deploy_terminal_notice'])

    def test_supersede_helper_preserves_armed_or_pending_callbacks(self):
        for active_state in ('armed', 'pending'):
            meta = {
                'deploy_handoff': {'batch_id': 'b1', 'continuation_state': active_state, 'at': 100.0},
                'deploy_callbacks': {'b1': {'batch_id': 'b1', 'state': active_state, 'updated_at': 100.0}},
            }
            self.assertEqual(worktree_integrator.supersede_failed_callback_on_human_turn(meta, at=200.0), {})

    def test_ensure_existing_worker_rehydrates_from_disk_or_rotates_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            native_id = '7238c352-0f19-4dfd-868e-6a8a1fd68f64'
            worker_sid = '89e006db-ea21-57e2-8d31-80109d43e60e'
            logs_dir = fake_home / '.gemini' / 'antigravity' / 'brain' / native_id / '.system_generated' / 'logs'
            logs_dir.mkdir(parents=True)
            tpath = logs_dir / 'transcript.jsonl'
            tpath.write_text('{}\n', encoding='utf-8')

            board = SimpleNamespace(
                lock=Lock(),
                sessions={},
                antigravity_transcripts={},
                rollout_paths={},
            )
            role = {'id': '2-2', 'name': '方向技术骨干', 'host': 'antigravity'}
            existing = {
                'worker_session_id': worker_sid,
                'provider': 'antigravity',
                'native_session_id': native_id,
                'cursor_seq': 10,
                'created_at': 100.0,
                'updated_at': 200.0,
            }
            with patch.object(team_orchestrator.Path, 'home', return_value=fake_home), \
                 patch.object(team_orchestrator, 'persist_observed'):
                res = team_orchestrator._ensure_existing_worker_registered(
                    board, self.root_sid, role, '/tmp/work', existing,
                )
            self.assertIs(res, existing)
            self.assertIn(worker_sid, board.sessions)
            self.assertEqual(board.sessions[worker_sid]['native_session_id'], native_id)
            self.assertEqual(board.antigravity_transcripts[worker_sid], str(tpath))

            # Missing on disk AND missing from board -> returns None so orchestrator rotates cleanly.
            missing_existing = {
                'worker_session_id': 'missing-worker-sid',
                'provider': 'antigravity',
                'native_session_id': 'nonexistent-native-id',
                'cursor_seq': 5,
            }
            with patch.object(team_orchestrator.Path, 'home', return_value=fake_home):
                res2 = team_orchestrator._ensure_existing_worker_registered(
                    board, self.root_sid, role, '/tmp/work', missing_existing,
                )
            self.assertIsNone(res2)
            self.assertNotIn('missing-worker-sid', board.sessions)


if __name__ == '__main__':
    unittest.main()
