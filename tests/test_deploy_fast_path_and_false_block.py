import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from threading import Lock
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import transcripts, worktree, worktree_integrator
from tatai.hosts.antigravity import app as antigravity_app
from tatai.storage.stores import WorktreeStore
from tatai.web.handlers import worktree as worktree_handlers


def _init_git_repo(path: Path) -> str:
    subprocess.run(['git', 'init', '-b', 'main'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=path, check=True, capture_output=True)
    (path / 'README.md').write_text('hello\n', encoding='utf-8')
    subprocess.run(['git', 'add', '-A'], cwd=path, check=True, capture_output=True)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=path, check=True, capture_output=True)
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=path, text=True).strip()


class DeployFastPathAndFalseBlockTests(unittest.TestCase):
    def test_clean_main_repo_is_not_blocked_by_active_main_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            _init_git_repo(repo)
            res = worktree.auto_commit_main_after_deploy(
                str(repo),
                active_main_fn=lambda _r: [{'session_id': 'peer-1', 'title': 'active peer'}],
                expected_branch='main',
                data_dir=Path(tmp) / 'data',
            )
            self.assertTrue(res['ok'])
            self.assertEqual(res['state'], 'skipped')
            self.assertEqual(res['reason'], 'clean')

    def test_dirty_main_repo_with_busy_session_still_skips_commit_without_blocking_settled_deploy(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            (repo / 'README.md').write_text('dirty\n', encoding='utf-8')

            res = worktree.auto_commit_main_after_deploy(
                str(repo),
                active_main_fn=lambda _r: [{'session_id': 'peer-1', 'title': 'active peer'}],
                expected_branch='main',
                data_dir=Path(tmp) / 'data',
            )
            self.assertFalse(res['ok'])
            self.assertEqual(res['blocker'], 'main_checkout_busy')

            # _finalize_verified_deploy should still settle the succeeded deploy instead of blocking batch.
            board = SimpleNamespace(lock=Lock(), sessions={}, followups={}, bump_event_seq=Mock())
            store = SimpleNamespace(
                get_settings=lambda: {'auto_commit_main_after_deploy': True, 'sync_remote_before_deploy': False},
                data_dir=Path(tmp) / 'data',
            )
            batch = {
                'batch_id': 'b-188',
                'batch_seq': 188,
                'target_branch': 'main',
                'target_commit': head,
                'sources': [{'merged_commit': head}],
                'sync_remote_before_deploy': False,
            }
            with patch.object(worktree_handlers, 'active_main_sessions', return_value=[{'session_id': 'peer-1'}]), \
                 patch.object(worktree_integrator, '_finish') as finish_mock:
                worktree_integrator._finalize_verified_deploy(
                    board, store, str(repo), batch, sid=None, final_answer='ok',
                )
            finish_mock.assert_called_once()
            _, kwargs = finish_mock.call_args
            self.assertNotIn('error', kwargs)
            self.assertEqual(kwargs['receipt']['state'], 'skipped')
            self.assertEqual(kwargs['receipt']['blocker'], 'main_checkout_busy')

    def test_cleaned_managed_worktree_session_counts_as_main_only_in_the_main_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            _init_git_repo(repo)
            real_repo = os.path.realpath(str(repo))
            managed_cleaned = {
                'session_id': 'wt-cleaned-1',
                'repo_root': real_repo,
                'worktree_path': str(Path(tmp) / 'wt'),
                'status': 'cleaned',
                'managed_by_tower': 1,
            }
            store = SimpleNamespace(data_dir=Path(tmp) / 'data')
            for cwd, is_main in ((managed_cleaned['worktree_path'], False), (real_repo, True)):
                with self.subTest(cwd=cwd):
                    active = [{'session_id': 'wt-cleaned-1', 'cwd': cwd}]
                    peers = worktree_handlers._main_sessions(
                        active, store, by_id={'wt-cleaned-1': managed_cleaned}, by_path={},
                    )
                    self.assertEqual(peers, {real_repo: active} if is_main else {})

    def test_project_deploy_script_runs_directly_and_settles_with_zero_llm(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            script = repo / '.tower' / 'deploy.sh'
            script.parent.mkdir(parents=True)
            marker = Path(tmp) / 'ran.txt'
            script.write_text(
                f'#!/bin/sh\necho "DEPLOYED:$TOWER_DEPLOY_BRANCH:$TOWER_DEPLOY_COMMIT" > "{marker}"\necho "health ok"\n',
                encoding='utf-8',
            )
            script.chmod(0o755)

            resolved = worktree_integrator._resolve_project_deploy_script(str(repo))
            self.assertEqual(resolved, script.resolve())

            board = SimpleNamespace(lock=Lock(), sessions={}, followups={}, bump_event_seq=Mock())
            store = SimpleNamespace(
                get_settings=lambda: {'auto_commit_main_after_deploy': True, 'sync_remote_before_deploy': False},
                renew_repo_lease=Mock(return_value=True),
                data_dir=Path(tmp) / 'data',
            )
            board.worktree_store = store
            batch = {
                'batch_id': 'b-fast-1',
                'batch_seq': 1,
                'target_branch': 'main',
                'target_commit': head,
                'sources': [{'merged_commit': head}],
                'lease_acquired_at': 1.0,
                'sync_remote_before_deploy': False,
            }
            with patch.object(worktree_integrator, '_finish') as finish_mock:
                worktree_integrator._run_project_deploy_script(board, str(repo), batch, resolved)
            self.assertEqual(marker.read_text(encoding='utf-8').strip(), f'DEPLOYED:main:{head}')
            finish_mock.assert_called_once()
            _, kwargs = finish_mock.call_args
            self.assertNotIn('error', kwargs)
            self.assertIn('0 模型调用', kwargs['final_answer'])
            self.assertIn('health ok', kwargs['final_answer'])

    def test_project_deploy_script_nonzero_exit_preserves_tail_and_triggers_llm_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            script = repo / '.tower' / 'deploy.sh'
            script.parent.mkdir(parents=True)
            # Emit >2500 chars of Vite noise followed by the real error at the very bottom.
            script.write_text(
                '#!/bin/sh\n'
                'i=0\n'
                'while [ $i -lt 60 ]; do\n'
                '  echo "../internal/webui/dist/assets/chunk-$i.js   120.00 kB | gzip: 40.00 kB"\n'
                '  i=$((i + 1))\n'
                'done\n'
                'echo "REAL_DEPLOY_ERROR: port 8787 unreachable"\n'
                'exit 2\n',
                encoding='utf-8',
            )
            script.chmod(0o755)

            board = SimpleNamespace(lock=Lock(), sessions={}, followups={}, bump_event_seq=Mock())
            store = SimpleNamespace(
                renew_repo_lease=Mock(return_value=True),
                data_dir=Path(tmp) / 'data',
            )
            board.worktree_store = store
            batch = {
                'batch_id': 'b-fast-2',
                'batch_seq': 2,
                'target_branch': 'main',
                'target_commit': head,
                'sources': [{'merged_commit': head}],
                'lease_acquired_at': 1.0,
            }
            # 1) Direct non-fallback mode finishes with REAL trailing error preserved (not truncated away).
            with patch.object(worktree_integrator, '_finish') as finish_mock:
                res_direct = worktree_integrator._run_project_deploy_script(
                    board, str(repo), batch, script.resolve(), allow_fallback=False,
                )
            self.assertTrue(res_direct['handled'])
            finish_mock.assert_called_once()
            _, kwargs = finish_mock.call_args
            self.assertIn('退出码 2', kwargs['error'])
            self.assertIn('REAL_DEPLOY_ERROR: port 8787 unreachable', kwargs['error_detail'])

            # 2) Default fallback mode returns handled=False so _run_batch automatically falls back to LLM.
            with patch.object(worktree_integrator, '_finish') as finish_mock:
                res_fb = worktree_integrator._run_project_deploy_script(
                    board, str(repo), batch, script.resolve(), allow_fallback=True,
                )
            self.assertFalse(res_fb['handled'])
            finish_mock.assert_not_called()
            self.assertIn('REAL_DEPLOY_ERROR: port 8787 unreachable', res_fb['output_tail'])

            enriched = worktree_integrator._with_deploy_script_fallback_context({'prompt': '原部署指令'}, res_fb)
            self.assertIn('【部署脚本失败自动回退】', enriched['prompt'])
            self.assertIn('REAL_DEPLOY_ERROR: port 8787 unreachable', enriched['prompt'])

    def test_tower_driven_deploy_script_bootstrap_and_troubleshoot_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            row = {'repo_root': str(repo), 'host': 'codex', 'session_id': 'int-1', 'meta': {}}
            batch = {
                'batch_id': 'b-boot-1',
                'batch_seq': 1,
                'target_branch': 'main',
                'target_commit': head,
                'sources': [{
                    'session_id': 's-1',
                    'title': 'feature',
                    'branch_name': 'tower/s-1',
                    'merged_commit': head,
                    'host': 'codex',
                    'request': {'source': 'auto_deploy_setting', 'authorized_by_setting': True},
                }],
            }
            req_without = worktree_integrator._batch_request(row, batch, manual=None)
            self.assertIn('【自动沉淀部署脚本】', req_without['prompt'])
            self.assertIn('.tower/deploy.sh', req_without['prompt'])

            script = repo / '.tower' / 'deploy.sh'
            script.parent.mkdir(parents=True)
            script.write_text('#!/bin/sh\necho ok\n', encoding='utf-8')
            req_with = worktree_integrator._batch_request(row, batch, manual=None)
            self.assertNotIn('【自动沉淀部署脚本】', req_with['prompt'])

            tb_batch = {
                'batch_id': 'b-tb-1',
                'batch_seq': 2,
                'kind': 'troubleshoot',
                'target_branch': 'main',
                'target_commit': head,
                'target_batch_id': None,
                'target_batch_seq': None,
                'user_prompt': '排查部署脚本失败',
            }
            tb_prompt = worktree_integrator._troubleshoot_prompt(row, tb_batch, host='codex', max_chars=20000)
            self.assertIn('同步修正该脚本', tb_prompt)

    def test_antigravity_recovered_launch_after_restart_does_not_trip_changed_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            data_dir = Path(tmp) / 'data'
            data_dir.mkdir()
            store = WorktreeStore(data_dir)
            store.set_settings({'auto_commit_main_after_deploy': False, 'sync_remote_before_deploy': False})
            row = worktree_integrator.ensure_repo_integrator(store, str(repo), host='antigravity')
            batch_id = str(uuid.uuid4())
            launch_id = str(uuid.uuid4())
            native_id = str(uuid.uuid4())
            sid = native_id
            t0 = time.time() - 120
            lease = store.acquire_repo_lease(str(repo), holder_kind='deploy', holder_id=batch_id,
                                           owner_session_id=row['session_id'], lease_ttl=120)
            batch = {
                'batch_id': batch_id,
                'batch_seq': 78,
                'kind': 'deploy',
                'target_branch': 'main',
                'target_commit': head,
                'state': 'started',
                'run_session_id': sid,
                'run_session_ids': [sid],
                'launch_id': launch_id,
                'batch_size': 1,
                'job_ids': [],
                'sources': [],
                'source_sessions': [],
                'started_at': t0,
                'queued_at': t0,
                'deploy_submitted_at': t0,
                'lease_acquired_at': lease['acquired_at'],
                'post_deploy_commit': None,
                'host': 'antigravity',
                'sync_remote_before_deploy': False,
            }
            with store._write() as conn:
                fresh = worktree_integrator._read_integrator(store, conn, os.path.realpath(str(repo)))
                worktree_integrator._save_batch(store, conn, fresh, batch, new=True)

            board = SimpleNamespace(
                lock=threading.RLock(),
                worktree_store=store,
                sessions={
                    sid: {
                        'session_id': sid,
                        'provider': 'antigravity',
                        'native_session_id': native_id,
                        'cwd': str(repo),
                        'status': 'running',
                        'created_at': t0,
                        'launch_id': launch_id,
                    }
                },
                followups={},
                excluded_sessions=set(),
                bump_event_seq=Mock(),
            )
            (data_dir / worktree_integrator._LOCAL_INSTALL_RECEIPT_FILE).write_text(json.dumps({
                'status': 'ok',
                'pid': 99999999,
                'repo_root': str(repo),
                'version': '1.1.83',
                'started_at': t0 + 30,
                'completed_at': t0 + 60,
            }), encoding='utf-8')
            with patch.object(paths, 'DATA_DIR', data_dir), \
                 patch.object(antigravity_app, 'persist_observed'), \
                 patch('tatai.hosts.antigravity.app.session_hosts.register', return_value=sid):
                worktree_integrator.reconcile_deployments(board, restarting=True)
                self.assertTrue(worktree_integrator._runtime(board)[batch_id]['restart_recovered'])

                launch_req_id = 'launch_' + launch_id.replace('-', '')
                self.assertTrue(worktree_integrator.recover_antigravity_launch(board, launch_id))
                bound_sid = antigravity_app._bind_antigravity_app_launch(
                    board, launch_id, native_id, authoritative=True,
                )
                self.assertEqual(bound_sid, sid)
                self.assertEqual(board.followups[sid]['client_request_id'], launch_req_id)
                self.assertEqual(board.followups[sid]['submitted_at'], t0)
                self.assertTrue(board.followups[sid]['restart_resumed'])

                board.sessions[sid].update(status='completed', last_event='Stop', status_pending=False)
                board.followups[sid]['status'] = 'completed'
                latest_row = store.get_repo_integrator(os.path.realpath(str(repo)))
                latest_batch = worktree_integrator._active_batch(latest_row)
                with patch.object(transcripts, 'read_raw_host_transcript', return_value={
                    'messages': [{'role': 'assistant', 'phase': 'final_answer',
                                  'text': f'ok\nTOWER_DEPLOY_VERIFIED {head}'}],
                    'revision': 1,
                }):
                    worktree_integrator._settle_batch(board, latest_row, latest_batch)
                settled = worktree_integrator._batches(store.get_repo_integrator(os.path.realpath(str(repo))))[-1]
                self.assertEqual(settled['state'], 'settled')

                # Genuinely different follow-up turn after restart must still be rejected.
                batch2_id = str(uuid.uuid4())
                lease2 = store.acquire_repo_lease(str(repo), holder_kind='deploy', holder_id=batch2_id,
                                                owner_session_id=row['session_id'], lease_ttl=120)
                batch2 = {**batch, 'batch_id': batch2_id, 'batch_seq': 79, 'lease_acquired_at': lease2['acquired_at']}
                with store._write() as conn:
                    fresh = worktree_integrator._read_integrator(store, conn, os.path.realpath(str(repo)))
                    worktree_integrator._save_batch(store, conn, fresh, batch2, new=True)
                worktree_integrator._runtime(board)[batch2_id] = {
                    'committing': False, 'launching': False, 'syncing': False,
                    'restart_recovered': True, 'reattached_at': time.monotonic(),
                }
                board.followups[sid] = {
                    'status': 'completed',
                    'submitted_at': t0 + 300,
                    'client_request_id': 'req_manual_other_turn',
                }
                latest_row2 = store.get_repo_integrator(os.path.realpath(str(repo)))
                worktree_integrator._settle_batch(board, latest_row2, worktree_integrator._active_batch(latest_row2))
                blocked2 = worktree_integrator._batches(store.get_repo_integrator(os.path.realpath(str(repo))))[-1]
                self.assertEqual(blocked2['state'], 'blocked')
                self.assertIn('部署会话或租约已变化', blocked2['message'])

    def test_script_deploy_reattaches_across_tower_self_restart_and_settles(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            for rel in ('macos/scripts/install-app.sh', 'tatai/core/worktree_integrator.py', '.tower/deploy.sh'):
                p = repo / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text('#!/bin/sh\necho ok\n', encoding='utf-8')
            subprocess.run(['git', 'add', '-A'], cwd=repo, check=True, capture_output=True)
            subprocess.run(['git', 'commit', '-m', 'tower files'], cwd=repo, check=True, capture_output=True)
            head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()

            data_dir = Path(tmp) / 'data'
            data_dir.mkdir()
            store = WorktreeStore(data_dir)
            store.set_settings({'auto_commit_main_after_deploy': True, 'sync_remote_before_deploy': False})
            row = worktree_integrator.ensure_repo_integrator(store, str(repo), host='antigravity')
            batch_id = str(uuid.uuid4())
            t0 = time.time() - 20
            lease = store.acquire_repo_lease(str(repo), holder_kind='deploy', holder_id=batch_id,
                                           owner_session_id=row['session_id'], lease_ttl=120)
            batch = {
                'batch_id': batch_id,
                'batch_seq': 80,
                'kind': 'deploy',
                'target_branch': 'main',
                'target_commit': head,
                'state': 'queued',
                'run_session_id': None,
                'launch_id': str(uuid.uuid4()),
                'batch_size': 1,
                'job_ids': [],
                'sources': [],
                'source_sessions': [],
                'started_at': None,
                'queued_at': t0,
                'lease_acquired_at': lease['acquired_at'],
                'post_deploy_commit': None,
                'host': 'antigravity',
                'sync_remote_before_deploy': False,
            }
            with store._write() as conn:
                fresh = worktree_integrator._read_integrator(store, conn, os.path.realpath(str(repo)))
                worktree_integrator._save_batch(store, conn, fresh, batch, new=True)

            receipt_file = data_dir / worktree_integrator._LOCAL_INSTALL_RECEIPT_FILE
            receipt_file.write_text(json.dumps({
                'status': 'installing',
                'pid': os.getpid(),
                'repo_root': str(repo),
                'version': '1.1.84',
                'started_at': time.time(),
            }), encoding='utf-8')

            board = SimpleNamespace(
                lock=threading.RLock(),
                worktree_store=store,
                sessions={},
                followups={},
                bump_event_seq=Mock(),
            )
            worktree_integrator.reconcile_deployments(board, restarting=True)
            rt = worktree_integrator._runtime(board).get(batch_id)
            self.assertIsNotNone(rt)
            self.assertTrue(rt['script_restart_recovered'])

            # Installer completes and exits.
            receipt_file.write_text(json.dumps({
                'status': 'ok',
                'pid': 99999999,
                'repo_root': str(repo),
                'version': '1.1.84',
                'started_at': time.time() - 5,
                'completed_at': time.time(),
            }), encoding='utf-8')
            worktree_integrator.reconcile_deployments(board)
            for worker in threading.enumerate():
                if worker.name == f'worktree-post-deploy-{batch_id[:8]}':
                    worker.join(5)
                    self.assertFalse(worker.is_alive())

            settled_row = store.get_repo_integrator(os.path.realpath(str(repo)))
            settled = worktree_integrator._batches(settled_row)[-1]
            self.assertEqual(settled['state'], 'settled')
            self.assertEqual(settled['deployed_commit'], head)
            self.assertIn('0 模型调用', settled['final_answer_summary'])

    def test_reconcile_does_not_false_block_long_running_script_deploy_past_lease_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            data_dir = Path(tmp) / 'data'
            data_dir.mkdir()
            store = WorktreeStore(data_dir)
            repo_root = os.path.realpath(str(repo))
            row = worktree_integrator.ensure_repo_integrator(store, repo_root, host='team')
            batch_id = str(uuid.uuid4())
            old_ts = time.time() - (worktree_integrator._LEASE_TTL + 60)
            lease = store.acquire_repo_lease(repo_root, holder_kind='deploy', holder_id=batch_id,
                                           owner_session_id=row['session_id'], lease_ttl=120)
            batch = {
                'batch_id': batch_id,
                'batch_seq': 230,
                'kind': 'deploy',
                'target_branch': 'main',
                'target_commit': head,
                'state': 'started',
                'deploy_mode': 'script',
                'deploy_script_pid': os.getpid(),
                'run_session_id': None,
                'launch_id': str(uuid.uuid4()),
                'batch_size': 1,
                'job_ids': [],
                'sources': [],
                'source_sessions': [],
                'started_at': old_ts,
                'synced_at': old_ts,
                'queued_at': old_ts - 5,
                'lease_acquired_at': lease['acquired_at'],
                'post_deploy_commit': None,
                'host': 'team',
                'sync_remote_before_deploy': True,
            }
            with store._write() as conn:
                fresh = worktree_integrator._read_integrator(store, conn, os.path.realpath(str(repo)))
                worktree_integrator._save_batch(store, conn, fresh, batch, new=True)

            board = SimpleNamespace(
                lock=threading.RLock(),
                worktree_store=store,
                sessions={},
                followups={},
                bump_event_seq=Mock(),
            )
            worktree_integrator._runtime(board)[batch_id] = {
                'committing': False,
                'launching': True,
                'syncing': False,
                'script_running': True,
            }
            worktree_integrator.reconcile_deployments(board)
            after = worktree_integrator._batches(store.get_repo_integrator(os.path.realpath(str(repo))))[-1]
            self.assertEqual(after['state'], 'started')

            # Even if script_running flag is cleared while the script PID is still alive, do not false-block.
            worktree_integrator._runtime(board)[batch_id]['script_running'] = False
            worktree_integrator.reconcile_deployments(board)
            after_pid_guard = worktree_integrator._batches(store.get_repo_integrator(os.path.realpath(str(repo))))[-1]
            self.assertEqual(after_pid_guard['state'], 'started')

    def test_reconcile_resets_session_wait_window_after_script_fallback_to_llm(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            head = _init_git_repo(repo)
            data_dir = Path(tmp) / 'data'
            data_dir.mkdir()
            store = WorktreeStore(data_dir)
            repo_root = os.path.realpath(str(repo))
            row = worktree_integrator.ensure_repo_integrator(store, repo_root, host='team')
            batch_id = str(uuid.uuid4())
            old_ts = time.time() - (worktree_integrator._LEASE_TTL + 90)
            lease = store.acquire_repo_lease(repo_root, holder_kind='deploy', holder_id=batch_id,
                                           owner_session_id=row['session_id'], lease_ttl=120)
            batch = {
                'batch_id': batch_id,
                'batch_seq': 231,
                'kind': 'deploy',
                'target_branch': 'main',
                'target_commit': head,
                'state': 'started',
                'deploy_mode': 'script',
                'deploy_script_pid': 99999999,
                'run_session_id': None,
                'launch_id': str(uuid.uuid4()),
                'batch_size': 1,
                'job_ids': [],
                'sources': [],
                'source_sessions': [],
                'started_at': old_ts,
                'synced_at': old_ts,
                'queued_at': old_ts - 5,
                'lease_acquired_at': lease['acquired_at'],
                'post_deploy_commit': None,
                'host': 'team',
                'sync_remote_before_deploy': True,
            }
            with store._write() as conn:
                fresh = worktree_integrator._read_integrator(store, conn, os.path.realpath(str(repo)))
                worktree_integrator._save_batch(store, conn, fresh, batch, new=True)

            board = SimpleNamespace(
                lock=threading.RLock(),
                worktree_store=store,
                sessions={},
                followups={},
                bump_event_seq=Mock(),
            )
            now = time.time()
            worktree_integrator._mark_script_deploy_fallback(
                store, os.path.realpath(str(repo)), batch_id, rel_script='.tower/deploy.sh', now=now,
            )
            worktree_integrator._runtime(board)[batch_id] = {
                'committing': False,
                'launching': True,
                'syncing': False,
                'script_running': False,
                'session_wait_since': now,
            }
            # Fresh fallback must not immediately time out based on the old synced_at.
            worktree_integrator.reconcile_deployments(board)
            after_fallback = worktree_integrator._batches(store.get_repo_integrator(os.path.realpath(str(repo))))[-1]
            self.assertEqual(after_fallback['state'], 'started')
            self.assertEqual(after_fallback['deploy_mode'], 'llm')
            self.assertIsNone(after_fallback['deploy_script_pid'])

            # Once the fallback wait window itself expires without an observable session, it should block.
            expired = time.time() - (worktree_integrator._LEASE_TTL + 5)
            worktree_integrator._runtime(board)[batch_id]['session_wait_since'] = expired
            worktree_integrator._mark_script_deploy_fallback(
                store, os.path.realpath(str(repo)), batch_id, rel_script='.tower/deploy.sh', now=expired,
            )
            worktree_integrator.reconcile_deployments(board)
            blocked = worktree_integrator._batches(store.get_repo_integrator(os.path.realpath(str(repo))))[-1]
            self.assertEqual(blocked['state'], 'blocked')
            self.assertIn('部署宿主未返回可观测会话', blocked['message'])

    def test_team_turn_coordinator_non_top_role_triggers_deploy_handoff(self):
        from tatai.core import team_orchestrator, teams

        sid = 'team-root-22-handoff'
        armed_at = 1000.0
        team_cfg = {
            'mode': 'hub',
            'coordinator_role': '3-1',
            'entry_role': '2-2',
            'roles': [
                {'id': '3-1', 'name': '高级架构师'},
                {'id': '2-2', 'name': '方向技术骨干'},
                {'id': '1-2', 'name': '执行研发'},
            ],
        }
        handoff_text = (
            '已完成隔离区验证。\n\n'
            '<tower-deploy-after-merge continue="true">合回主干并部署生产环境</tower-deploy-after-merge>'
        )
        entries = [
            {'seq': 1, 'entry_kind': 'user', 'role_id': None, 'text': '@2-2 要', 'meta': {}, 'created_at': 999.0},
            {
                'seq': 2,
                'entry_kind': 'role_reply',
                'role_id': '2-2',
                'text': handoff_text,
                'meta': {'is_coordinator': True, 'is_intermediate': False},
                'created_at': 1005.0,
            },
        ]
        record = {'session_id': sid, 'meta': {'auto_merge_armed_at': armed_at}}
        board = SimpleNamespace(lock=threading.RLock())
        with patch.object(teams, 'is_team_session', return_value=True), \
             patch.object(teams, 'get_team_session', return_value={'config': team_cfg}), \
             patch.object(teams, 'list_ledger_entries', return_value=entries):
            text, role_id = worktree_handlers._latest_worktree_reply(board, sid, armed_at)
            self.assertEqual(role_id, '2-2')
            self.assertIn('<tower-deploy-after-merge', text)
            decision = worktree_handlers._read_agent_delivery_decision(board, sid, record)
            self.assertEqual(decision['action'], 'deploy')
            self.assertTrue(decision['continue_after_deploy'])
            self.assertEqual(decision['deploy_parsed'].get('role_id'), '2-2')

        cancel_entries = [
            {
                'seq': 3,
                'entry_kind': 'role_reply',
                'role_id': '2-2',
                'text': '取消旧回调',
                'meta': {
                    'is_coordinator': True,
                    'is_intermediate': False,
                    '_deploy_callback_cancel_control': '<tower-cancel-deploy-callback batch="230" />',
                },
                'created_at': 1010.0,
            },
        ]
        with patch.object(teams, 'list_ledger_entries', return_value=cancel_entries), \
             patch.object(worktree_handlers, 'apply_agent_deploy_callback_cancel', return_value=True) as cancel_mock:
            ok = team_orchestrator._apply_coordinator_deploy_callback_cancel(board, sid, team_cfg, 1)
            self.assertTrue(ok)
            cancel_mock.assert_called_once_with(board, sid, text='<tower-cancel-deploy-callback batch="230" />')

    def test_team_subworker_reply_with_handoff_tag_is_ignored(self):
        from tatai.core import teams

        sid = 'team-root-subworker-ignored'
        armed_at = 1000.0
        team_cfg = {
            'mode': 'hub',
            'coordinator_role': '3-1',
            'entry_role': '2-2',
            'roles': [
                {'id': '3-1', 'name': '高级架构师'},
                {'id': '2-2', 'name': '方向技术骨干'},
                {'id': '1-2', 'name': '执行研发'},
            ],
        }
        entries = [
            {'seq': 1, 'entry_kind': 'user', 'role_id': None, 'text': '执行任务', 'meta': {}, 'created_at': 999.0},
            {
                'seq': 2,
                'entry_kind': 'role_reply',
                'role_id': '2-2',
                'text': '<tower-deploy-after-merge>子角色越权发版</tower-deploy-after-merge>',
                'meta': {'is_coordinator': False, 'is_intermediate': False},
                'created_at': 1005.0,
            },
            {
                'seq': 3,
                'entry_kind': 'role_reply',
                'role_id': '1-2',
                'text': '<tower-deploy-after-merge>执行研发越权发版</tower-deploy-after-merge>',
                'meta': {'is_coordinator': False, 'is_intermediate': False},
                'created_at': 1006.0,
            },
        ]
        record = {'session_id': sid, 'meta': {'auto_merge_armed_at': armed_at}}
        board = SimpleNamespace(lock=threading.RLock())
        with patch.object(teams, 'is_team_session', return_value=True), \
             patch.object(teams, 'get_team_session', return_value={'config': team_cfg}), \
             patch.object(teams, 'list_ledger_entries', return_value=entries):
            text, role_id = worktree_handlers._latest_worktree_reply(board, sid, armed_at)
            self.assertIsNone(text)
            self.assertIsNone(role_id)
            decision = worktree_handlers._read_agent_delivery_decision(board, sid, record)
            self.assertEqual(decision['action'], 'hold')


if __name__ == '__main__':
    unittest.main()
