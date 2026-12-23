"""Regression tests for async-watch team sub-worker re-homing and Codex archive guards."""
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / 'scripts')
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import app_server_bridge
from tatai import paths
from tatai.core import schedule_engine, schedule_store, team_orchestrator, teams
from tatai.web.handlers import schedules as schedules_handler


class _TempDataTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self._patches = [
            patch.object(paths, 'DATA_DIR', self.data_dir),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _create_team_with_retired_worker(self, root_sid='team-root-1', worker_sid='worker-codex-1'):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        teams.enable_team_session(root_sid, cfg, virtual_root=True, data_dir=self.data_dir)
        teams.bind_worker_session(root_sid, '1-2', worker_sid, 'codex', worker_sid, data_dir=self.data_dir)
        # Rotate @1-2 to a newer worker so `worker_sid` is now only in team_worker_history (retired).
        teams.bind_worker_session(root_sid, '1-2', 'worker-codex-2', 'codex', 'worker-codex-2', data_dir=self.data_dir)
        return root_sid, worker_sid


class WatchTeamWorkerRehomeTests(_TempDataTestCase):
    def test_normalize_team_worker_target_rehomes_script_watch_and_followup(self):
        root_sid, worker_sid = self._create_team_with_retired_worker()
        payload = {
            'job_kind': 'async_watch',
            'target_kind': 'script_check',
            'created_by_session_id': worker_sid,
            'target_config': {
                'script_type': 'py',
                'condition': 'exit_zero',
                'escalate_target': {
                    'target_kind': 'session_followup',
                    'target_config': {
                        'session_id': worker_sid,
                        'prompt': '读取查询结果',
                    },
                },
            },
        }
        schedules_handler._normalize_team_worker_target(payload)
        self.assertEqual(payload['created_by_session_id'], root_sid)
        self.assertEqual(payload['target_config']['escalate_target']['target_config']['session_id'], root_sid)

        direct_payload = {
            'job_kind': 'async_watch',
            'target_kind': 'session_followup',
            'created_by_session_id': worker_sid,
            'target_config': {'session_id': worker_sid, 'prompt': '继续排查'},
        }
        schedules_handler._normalize_team_worker_target(direct_payload)
        self.assertEqual(direct_payload['created_by_session_id'], root_sid)
        self.assertEqual(direct_payload['target_config']['session_id'], root_sid)

    def test_schedule_engine_followup_rehomes_legacy_retired_worker_to_team_root(self):
        root_sid, worker_sid = self._create_team_with_retired_worker()

        class _FakeBoard:
            def __init__(self):
                import threading
                self.lock = threading.RLock()
                self.sessions = {
                    root_sid: {'session_id': root_sid, 'provider': 'antigravity', 'cwd': str(self.data_dir) if hasattr(self, 'data_dir') else '/tmp'},
                }

        board = _FakeBoard()
        board.sessions[root_sid]['cwd'] = str(self.data_dir)
        engine = schedule_engine.ScheduleEngine(board)
        started_team_sids = []

        def fake_start_team(entry, sid, prompt, request_id, system_trigger, clean_display):
            started_team_sids.append(sid)
            return True

        entry = types.SimpleNamespace(
            job={'job_id': 'sched_test1', 'job_kind': 'async_watch', 'overlap_policy': 'queue', 'spawn_depth': 0},
            run={'run_id': 'srun_test1', 'target_session_id': worker_sid},
            active_sid=None,
            cancel=threading.Event(),
        )
        with patch.object(engine, '_start_team', side_effect=fake_start_team), \
             patch.object(engine, '_watch_wakeup_still_live', return_value=True), \
             patch.object(engine, '_restore_worktree'), \
             patch.object(engine, '_metadata'), \
             patch.object(schedule_engine, 'session_busy', return_value=False):
            res = engine._followup(entry, {'session_id': worker_sid, 'prompt': '回收结果'}, '回收结果', 10**12, None, '回收结果')

        self.assertIsNone(res)
        self.assertEqual(started_team_sids, [root_sid])

    def test_archive_retired_codex_worker_skips_when_referenced_by_active_watch(self):
        root_sid, worker_sid = self._create_team_with_retired_worker()
        job = schedule_store.create_job({
            'name': 'active watch on worker',
            'job_kind': 'async_watch',
            'schedule_kind': 'once',
            'run_at': time.time() + 300,
            'target_kind': 'session_followup',
            'created_by_session_id': worker_sid,
            'target_config': {'session_id': worker_sid, 'prompt': 'wake'},
            'watch_meta': {'summary': 'waiting'},
        })
        self.assertTrue(schedule_store.has_active_job_for_session((worker_sid,)))

        prev_worker = {'provider': 'codex', 'worker_session_id': worker_sid, 'native_session_id': worker_sid}
        with patch.object(team_orchestrator, 'schedule_archive_codex_background_thread', return_value=True) as mock_arch:
            archived = team_orchestrator._retire_replaced_codex_worker(
                None, root_sid, prev_worker, new_worker_sid='worker-codex-2',
            )
        self.assertFalse(archived)
        mock_arch.assert_not_called()

        # Once the watch is deleted/completed, archiving proceeds normally.
        schedule_store.delete_job(job['job_id'])
        self.assertFalse(schedule_store.has_active_job_for_session((worker_sid,)))
        with patch.object(team_orchestrator, 'schedule_archive_codex_background_thread', return_value=True) as mock_arch2:
            archived2 = team_orchestrator._retire_replaced_codex_worker(
                None, root_sid, prev_worker, new_worker_sid='worker-codex-2',
            )
        self.assertTrue(archived2)
        mock_arch2.assert_called_once_with(worker_sid)


class CodexArchivedThreadFallbackTests(unittest.TestCase):
    def test_archived_thread_error_matcher(self):
        self.assertTrue(app_server_bridge._archived_thread_error(
            'session 01a2984d-7c96-7250-9c95-5eb5c4b39234 is archived. Run `codex unarchive 01a2984d-7c96-7250-9c95-5eb5c4b39234` to unarchive it first.'
        ))
        self.assertFalse(app_server_bridge._archived_thread_error('already has an active writer'))

    def test_unarchive_thread_prefers_rpc_and_falls_back_to_cli(self):
        bridge = object.__new__(app_server_bridge.AppServerBridge)
        calls = []

        def ok_request(method, params):
            calls.append((method, params))
            return {}

        bridge._request = ok_request
        bridge._unarchive_thread('tid-rpc-1')
        self.assertEqual(calls, [('thread/unarchive', {'threadId': 'tid-rpc-1'})])

        def fail_request(method, params):
            raise app_server_bridge.BridgeError('method not found')

        bridge._request = fail_request
        fake_proc = unittest.mock.Mock(returncode=0, stdout='', stderr='')
        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value='/usr/local/bin/codex'), \
             patch.object(app_server_bridge.subprocess, 'run', return_value=fake_proc) as mock_run:
            bridge._unarchive_thread('tid-cli-2')
        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args[0][0], ['/usr/local/bin/codex', 'unarchive', 'tid-cli-2'])


if __name__ == '__main__':
    unittest.main()
