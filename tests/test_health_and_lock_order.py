"""Regression tests for board.lock ordering in auto-merge and /health lock probing."""
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.web import routes
from tatai.web.handlers import worktree as worktree_handlers


class _TrackingRLock:
    def __init__(self):
        self._lock = threading.RLock()
        self.depth = 0

    def acquire(self, blocking=True, timeout=-1):
        ok = self._lock.acquire(blocking, timeout)
        if ok:
            self.depth += 1
        return ok

    def release(self):
        self.depth -= 1
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


class HealthAndLockOrderTests(unittest.TestCase):
    def test_get_health_returns_200_when_board_lock_is_available(self):
        sent = []
        server = SimpleNamespace(
            lock=threading.RLock(),
            booted_at=100.0,
            observed_since=101.0,
        )
        handler = SimpleNamespace(
            path='/health?scope=runtime',
            server=server,
            send_json=lambda code, body: sent.append((code, body)),
        )
        with patch.object(routes, 'RUNTIME', {'pid': 12345}):
            routes.get_health(handler, '/health', None)
        self.assertEqual(len(sent), 1)
        code, body = sent[0]
        self.assertEqual(code, 200)
        self.assertEqual(body['booted_at'], 100.0)
        # Ensure lock was released after probing
        self.assertTrue(server.lock.acquire(blocking=False))
        server.lock.release()

    def test_get_health_returns_503_and_dumps_when_board_lock_is_blocked(self):
        lock = threading.RLock()
        held = threading.Event()
        release = threading.Event()

        def hold():
            with lock:
                held.set()
                release.wait(timeout=5.0)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.assertTrue(held.wait(timeout=2.0))
        sent = []
        server = SimpleNamespace(lock=lock, booted_at=100.0, observed_since=101.0)
        handler = SimpleNamespace(
            path='/health?scope=runtime',
            server=server,
            send_json=lambda code, body: sent.append((code, body)),
        )
        try:
            with patch.object(routes, 'RUNTIME', {'pid': 12345}), \
                 patch.object(routes, 'HEALTH_LOCK_TIMEOUT', 0.05), \
                 patch.object(routes, '_last_health_dump_at', 0.0), \
                 patch.object(routes.faulthandler, 'dump_traceback') as dump_mock:
                routes.get_health(handler, '/health', None)
        finally:
            release.set()
            holder.join(timeout=2.0)

        self.assertEqual(len(sent), 1)
        code, body = sent[0]
        self.assertEqual(code, 503)
        self.assertEqual(body['error'], 'board_lock_timeout')
        dump_mock.assert_called_once()

    def test_run_auto_merge_reads_deploy_handoff_outside_board_lock(self):
        lock = _TrackingRLock()
        observed_lock_depths = []
        updated_metas = []

        record = {
            'session_id': 'wt-1',
            'repo_root': '/tmp/repo',
            'worktree_path': '/tmp/repo-wt',
            'branch_name': 'tower/wt-1',
            'host': 'codex',
            'channel': 'cli',
            'meta': {'auto_merge_armed_at': 100.0},
        }
        job = {
            'job_id': 'job-1',
            'repo_root': '/tmp/repo',
            'target_branch': 'main',
            'turn_key': 'turn-1',
            'deploy_requested': False,
            'deploy_summary': None,
            'head_commit': 'abc',
            'conflict_attempts': 0,
            'blocked_at': None,
            'meta': {},
            'state': 'merging',
        }
        lease = {'repo_root': '/tmp/repo', 'holder_kind': 'auto_merge', 'holder_id': 'job-1', 'acquired_at': 100.0}

        class FakeStore:
            def get_worktree(self, sid):
                return record

            def get_repo_lease(self, root):
                return lease

            def renew_repo_lease(self, *args, **kwargs):
                return True

            def release_repo_lease(self, *args, **kwargs):
                return True

            def update_worktree_meta(self, sid, patch_dict):
                updated_metas.append((sid, patch_dict))
                record['meta'].update(patch_dict)
                return record

            def list_worktrees(self, repo_root=None):
                return [record]

        board = SimpleNamespace(
            lock=lock,
            sessions={'sid-1': {'status': 'completed', 'cwd': '/tmp/repo-wt'}},
            followups={},
            bump_event_seq=lambda: None,
        )

        def fake_latest_handoff(b, sid, armed_at):
            observed_lock_depths.append(b.lock.depth)
            return 'Deploy summary from transcript'

        merge_result = {
            'state': 'merged',
            'target_branch': 'main',
            'head_commit': 'def456',
            'merged_commit': 'def456',
            'message': 'merged',
        }

        with patch.object(worktree_handlers, '_latest_deploy_handoff', side_effect=fake_latest_handoff), \
             patch.object(worktree_handlers, '_transition_integration_job', return_value={**job, 'state': 'merged'}), \
             patch.object(worktree_handlers, '_queue_deploy_handoff', return_value=False), \
             patch.object(worktree_handlers.worktree, 'auto_merge_worktree', return_value=merge_result), \
             patch.object(worktree_handlers.worktree_integrator, 'record_merge_event'), \
             patch.object(worktree_handlers.worktree_integrator, 'dispatch_deployments'):
            worktree_handlers._run_auto_merge(board, 'sid-1', record, FakeStore(), job, lease)

        self.assertEqual(observed_lock_depths, [0])
        self.assertTrue(updated_metas)
        self.assertEqual(
            updated_metas[0][1]['deferred_deploy']['deploy_summary'],
            'Deploy summary from transcript',
        )


if __name__ == '__main__':
    unittest.main()
