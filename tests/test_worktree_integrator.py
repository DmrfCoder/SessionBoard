"""Focused regressions for the repository integration and deployment lifecycle."""

from datetime import datetime, timezone
from pathlib import Path
import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import dispatch, events, session_search, team_orchestrator, teams, transcript_tail_store, transcripts, worktree
from tatai.core import worktree_integrator as integration
from tatai.hosts.claude import turns as claude_turns
from tatai.web import routes, summary
from tatai.web.handlers import worktree as handlers
from tatai.web.limits import MAX_PROMPT_CHARS
from tests.test_worktree_core import GitWorktreeFixture


class WorktreeIntegratorTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.store.set_settings({'auto_commit_main_after_deploy': False})
        self.board = self.make_board()
        self.addCleanup(lambda: transcript_tail_store.flush(self.board))
        self.launched = []
        self.merge_replies = {}
        self.launch = self.enterContext(patch.object(
            handlers.WorktreeLaunch, 'run', autospec=True, side_effect=self.launch_batch,
        ))
        self.dispatch_internal = dispatch.dispatch_worktree_internal_followup
        self.report_followup = self.enterContext(patch.object(dispatch, 'dispatch_worktree_internal_followup'))

    def make_board(self, **fields):
        return SimpleNamespace(
            lock=threading.RLock(), worktree_store=self.store, sessions={}, followups={}, pending_cli_followups={},
            excluded_sessions=set(), rollout_paths={}, archived_sessions={}, read_markers={},
            antigravity_transcripts={}, claude_transcripts={},
            bump_event_seq=Mock(), **fields,
        )

    def add_task(self, cwd, *, status='completed', title='发布工单'):
        sid = str(uuid.uuid4())
        self.board.sessions[sid] = {
            'session_id': sid, 'cwd': str(cwd), 'status': status, 'provider': 'codex',
            'observed_by_board': True, 'updated_at': time.time(), 'title': title,
        }
        return sid

    def add_merge(self, name, *, deploy=True, host='codex'):
        sid = self.add_task(self.repo, title=name)
        record, checkout = self.create(sid, host=host, auto_deploy_after_merge=deploy)
        self.board.sessions[sid]['cwd'] = str(checkout)
        (checkout / f'{name}.txt').write_text(name)
        handlers.arm_worktree_auto_merge(self.board, sid, prompt='修复问题并部署到生产环境' if deploy else None)
        if not deploy:
            self.merge_replies[sid] = self.store.get_worktree(sid)['meta']['auto_merge_armed_at']
        return sid

    def launch_batch(self, launch, _handler):
        self.assertEqual(launch.payload['worktree_mode'], 'direct')
        self.assertEqual(launch.payload['folderPath'], str(self.repo))
        sid = self.add_task(self.repo, status='running')
        self.launched.append((sid, launch.payload['prompt']))
        return 201, {'threadId': sid}

    def dispatch(self):
        read_reply = handlers._latest_worktree_reply

        def reply(board, sid, at):
            if sid in self.merge_replies and self.merge_replies[sid] == at:
                return '<tower-merge-to-main />', None
            return read_reply(board, sid, at)

        with patch.object(handlers, '_latest_worktree_reply', side_effect=reply):
            handlers.dispatch_ready_worktree_auto_merges(self.board)
            for _ in range(6):
                workers = [worker for worker in threading.enumerate()
                           if worker.name.startswith(('worktree-auto-merge-', 'worktree-post-deploy-'))]
                if not workers:
                    break
                for worker in workers:
                    worker.join(10)
                    self.assertFalse(worker.is_alive())
            else:
                self.fail('Worktree workers did not settle')

    def row(self):
        return self.store.get_repo_integrator(str(self.repo))

    def handoff(self, sid):
        return self.store.get_worktree(sid)['meta']['deploy_handoff']

    def callback(self, sid, batch_id=None):
        return integration.resolve_deploy_callback(self.store.get_worktree(sid), batch_id=batch_id)

    def write_callback_batch(self, batch):
        with self.store._write() as conn:
            return integration._update_sources(self.store, conn, self.row(), batch)

    @staticmethod
    def newer_batch(batch, *, seq):
        source = batch['sources'][0]
        return {
            **batch, 'batch_id': str(uuid.uuid4()), 'batch_seq': seq, 'state': 'queued',
            'deferred_install': None,
            'sources': [{**source, 'job_id': None, 'request_at': source['request_at'] + seq}],
        }

    def test_recent_human_turn_does_not_invalidate_registered_batch_or_pending_delivery(self):
        sid = self.add_merge('keep-callback')
        self.dispatch()
        batch = self.latest_batch()
        self.assertEqual(self.callback(sid)['state'], 'armed')
        self.assertIn('自动回调 · 汇报结果 · armed', integration.deployment_status_lines(self.handoff(sid)))
        self.board.sessions[sid]['status'] = 'running'
        later = time.time()
        self.store.update_worktree_meta(sid, {'post_deploy_continue_reset_at': later, 'last_human_turn_at': later})
        integration._finish(self.board, str(self.repo), batch['batch_id'], final_answer='部署已通过')
        self.assertEqual(self.callback(sid)['state'], 'pending')
        self.report_followup.assert_not_called()
        self.board.sessions[sid]['status'] = 'completed'
        integration.flush_pending_post_deploy_continuations(self.board)
        self.report_followup.assert_called_once()
        self.assertEqual(self.callback(sid)['state'], 'dispatched')

    def test_premerge_cancel_is_inherited_and_terminal_cancellation_can_replay(self):
        sid = self.add_merge('cancel-before-merge')
        self.board.notify_feishu_activity = Mock()
        self.store.update_worktree_meta(sid, {'auto_merge_request_id': 'deploy-turn'})
        initial = self.callback(sid)
        self.assertEqual((initial['batch_id'], initial['batch_state'], initial['state']), (None, 'queued', 'armed'))
        self.assertEqual(integration.cancel_deploy_callback(self.board, sid)['state'], 'canceled')
        self.assertTrue(self.callback(sid)['can_restore'])
        self.assertEqual(integration.restore_deploy_callback(self.board, sid)['state'], 'armed')
        integration.cancel_deploy_callback(self.board, sid, actor='model')
        self.dispatch()
        batch = self.latest_batch()
        meta = self.store.get_worktree(sid)['meta']
        entry = meta['deploy_callbacks'][batch['batch_id']]
        self.assertEqual(entry['handoff_request_id'], 'deploy-turn')
        self.assertEqual(entry['handoff_turn_at'], initial['handoff_turn_at'])
        self.assertEqual((entry['state'], entry['reason']), ('canceled', 'model_canceled'))
        integration._finish(self.board, str(self.repo), batch['batch_id'], final_answer='服务正常')
        notice = self.store.get_worktree(sid)['meta']['deploy_terminal_notice']
        self.assertEqual((notice['batch_id'], notice['batch_state'], notice['callback_state'], notice['reason']),
                         (batch['batch_id'], 'settled', 'canceled', 'model_canceled'))
        self.board.notify_feishu_activity.assert_called_once()
        self.report_followup.assert_not_called()
        with self.assertRaises(handlers.WorktreeRequestError) as rejected:
            integration.restore_deploy_callback(self.board, sid, batch_id=batch['batch_id'])
        self.assertEqual(rejected.exception.status, 409)

        def finish_report(board, reporter, prompt, request_id, *, task_kind):
            self.assertIn('服务正常', prompt)
            self.assertFalse(board.lock._is_owned())
            handlers.finish_post_deploy_report(board, reporter, request_id, completed=True)

        self.report_followup.side_effect = finish_report
        replayed = integration.replay_deploy_callback(self.board, sid, batch_seq=batch['batch_seq'])
        self.assertEqual(replayed['state'], 'reported')
        self.assertIn('_replay_', self.report_followup.call_args.args[3])
        self.assertEqual(self.handoff(sid)['continuation_state'], 'reported')
        self.assertEqual(self.store.get_worktree(sid)['meta']['deploy_callbacks'][batch['batch_id']]['replay_count'], 1)

    def test_deferred_install_callback_can_restore_and_survives_later_human_turn(self):
        sid = self.add_merge('restore-deferred-install')
        self.dispatch()
        batch_id = self.latest_batch()['batch_id']
        integration._finish(self.board, str(self.repo), batch_id, error='等待安装',
                            deferred_install={'status': 'waiting'})
        self.assertEqual(self.callback(sid)['batch_state'], 'deferred_waiting')
        self.assertTrue(self.callback(sid)['can_cancel'])
        integration.cancel_deploy_callback(self.board, sid, batch_id=batch_id)
        with self.assertRaises(handlers.WorktreeRequestError):
            integration.restore_deploy_callback(self.board, sid, batch_id=batch_id, batch_seq=2)
        self.assertEqual(integration.restore_deploy_callback(self.board, sid, batch_seq=1)['state'], 'armed')
        later = time.time()
        self.store.update_worktree_meta(sid, {'post_deploy_continue_reset_at': later, 'last_human_turn_at': later})
        integration._apply_deferred_install_outcome(self.board, self.store, str(self.repo), batch_id, {'status': 'ok'})
        self.report_followup.assert_called_once()
        self.assertEqual(self.callback(sid)['state'], 'dispatched')

    def test_newer_batch_supersedes_old_callback_and_late_block_is_reported_without_model(self):
        sid = self.add_merge('superseded-blocked')
        self.board.notify_feishu_activity = Mock()
        self.dispatch()
        older = self.latest_batch()
        older_id = older['batch_id']
        integration._finish(self.board, str(self.repo), older_id, error='等待安装',
                            deferred_install={'status': 'waiting'})
        newer = self.newer_batch(older, seq=2)
        self.assertFalse(self.write_callback_batch(newer))
        self.assertEqual(self.callback(sid)['batch_id'], newer['batch_id'])
        old = self.store.get_worktree(sid)['meta']['deploy_callbacks'][older_id]
        self.assertEqual((old['state'], old['reason'], old['superseded_by_batch']),
                         ('superseded', 'newer_deploy_batch', newer['batch_id']))
        self.assertIsNone(self.store.get_worktree(sid)['meta'].get('deploy_terminal_notice'))
        integration._apply_deferred_install_outcome(
            self.board, self.store, str(self.repo), older_id, {'status': 'failed', 'error': '安装失败'},
        )
        self.report_followup.assert_not_called()
        self.board.notify_feishu_activity.assert_called_once()
        notice = self.store.get_worktree(sid)['meta']['deploy_terminal_notice']
        self.assertEqual((notice['batch_id'], notice['batch_state'], notice['callback_state']),
                         (older_id, 'blocked', 'superseded'))
        self.assertTrue(self.callback(sid, older_id)['can_replay'])
        self.assertEqual(self.callback(sid)['state'], 'armed')
        self.assertEqual(integration.replay_deploy_callback(self.board, sid, batch_id=older_id)['state'], 'dispatched')
        self.assertIn('安装失败', self.report_followup.call_args.args[2])
        self.assertEqual(self.handoff(sid)['batch_id'], newer['batch_id'])

    def test_pending_callback_cancel_and_dispatch_failure_write_terminal_notices(self):
        sid = self.add_merge('failed-delivery')
        self.board.notify_feishu_activity = Mock()
        self.dispatch()
        batch_id = self.latest_batch()['batch_id']
        self.board.sessions[sid]['status'] = 'running'
        integration._finish(self.board, str(self.repo), batch_id, error='健康核验失败')
        self.assertTrue(self.callback(sid)['can_cancel'])
        canceled = integration.cancel_deploy_callback(self.board, sid)
        self.assertTrue(canceled['can_replay'])
        self.assertIsNone(self.store.get_worktree(sid)['meta']['pending_post_deploy_continuation'])
        self.assertEqual(self.store.get_worktree(sid)['meta']['deploy_terminal_notice']['callback_state'], 'canceled')
        self.board.sessions[sid]['status'] = 'completed'
        self.report_followup.side_effect = RuntimeError('宿主启动失败')
        with self.assertLogs(integration.__name__, 'WARNING'):
            first = integration.replay_deploy_callback(self.board, sid, batch_seq=1)
            second = integration.replay_deploy_callback(self.board, sid, batch_seq=1)
        self.assertEqual((first['state'], second['reason']), ('failed', 'dispatch_error'))
        self.assertNotEqual(*(call.args[3] for call in self.report_followup.call_args_list))
        meta = self.store.get_worktree(sid)['meta']
        self.assertEqual(meta['deploy_callbacks'][batch_id]['replay_count'], 2)
        notice = meta['deploy_terminal_notice']
        self.assertEqual((notice['batch_id'], notice['batch_state'], notice['callback_state'], notice['reason']),
                         (batch_id, 'blocked', 'failed', 'dispatch_error'))
        self.assertIn('健康核验失败', notice['summary'])
        self.assertEqual(self.board.notify_feishu_activity.call_count, 3)

    def test_legacy_view_is_read_only_and_batch_history_is_bounded(self):
        sid = self.add_merge('legacy-callback')
        self.dispatch()
        batch = self.latest_batch()
        old_id = batch['batch_id']
        self.store.update_worktree_meta(sid, {
            'deploy_callbacks': None, 'deploy_handoff': {**self.handoff(sid), 'state': 'settled'},
            'post_deploy_continue_reset_at': time.time(),
        })
        before = self.store.get_worktree(sid)
        view = integration.resolve_deploy_callback(before)
        self.assertEqual((view['state'], view['can_replay']), ('superseded', True))
        self.assertEqual(before, self.store.get_worktree(sid))
        newer_ids = [self.newer_batch(batch, seq=seq) for seq in range(2, 13)]
        for newer in newer_ids:
            self.write_callback_batch(newer)
        entries = self.store.get_worktree(sid)['meta']['deploy_callbacks']
        self.assertEqual(set(entries), {newer['batch_id'] for newer in newer_ids[-10:]})
        self.assertIsNone(self.callback(sid, old_id))
        self.assertEqual(self.callback(sid)['state'], 'armed')

    def test_dismissing_a_blocked_batch_removes_its_pending_delivery(self):
        sid = self.add_merge('dismiss-blocked')
        self.dispatch()
        batch_id = self.latest_batch()['batch_id']
        self.board.sessions[sid]['status'] = 'running'
        integration._finish(self.board, str(self.repo), batch_id, error='部署受阻')
        self.assertEqual(self.callback(sid)['state'], 'pending')
        integration.dismiss_blocker(self.board, self.row()['session_id'], {'batch_id': batch_id})
        callback = self.callback(sid)
        self.assertEqual((callback['batch_state'], callback['state'], callback['reason']),
                         ('dismissed', 'dismissed', 'batch_dismissed'))
        self.assertFalse(any(callback[key] for key in ('can_cancel', 'can_restore', 'can_replay')))
        self.board.sessions[sid]['status'] = 'completed'
        integration.flush_pending_post_deploy_continuations(self.board)
        self.report_followup.assert_not_called()

    def test_historical_replay_waits_behind_another_batch_delivery(self):
        sid = self.add_merge('queued-replay')
        self.dispatch()
        older = self.latest_batch()
        older_id = older['batch_id']
        integration.cancel_deploy_callback(self.board, sid, batch_id=older_id)
        integration._finish(self.board, str(self.repo), older_id, final_answer='旧批次已生效')
        newer = self.newer_batch(older, seq=2)
        self.write_callback_batch(newer)
        self.write_callback_batch({**newer, 'state': 'settled', 'final_answer_summary': '新批次已生效'})
        self.board.sessions[sid]['status'] = 'running'
        self.assertEqual(integration.replay_deploy_callback(self.board, sid, batch_seq=1)['state'], 'pending')
        self.assertEqual(self.store.get_worktree(sid)['meta']['pending_post_deploy_continuation']['batch_seq'], 2)
        self.board.sessions[sid]['status'] = 'completed'
        self.report_followup.side_effect = lambda board, reporter, prompt, request_id, **_: (
            handlers.finish_post_deploy_report(board, reporter, request_id, completed=True)
        )
        integration.flush_pending_post_deploy_continuations(self.board)
        integration.flush_pending_post_deploy_continuations(self.board)
        self.assertEqual(self.report_followup.call_count, 2)
        self.assertIn('新批次已生效', self.report_followup.call_args_list[0].args[2])
        self.assertIn('旧批次已生效', self.report_followup.call_args_list[1].args[2])
        self.assertEqual(self.callback(sid, older_id)['state'], 'reported')
        self.assertEqual(self.callback(sid)['state'], 'reported')

    def setup_deploy_remote(self, *, seed=True, upstream=True):
        self.remote = self.root / 'remote.git'
        self.remote_name = 'origin/release'
        self.remote_ref = 'refs/heads/releases/stable'
        self.git(self.root, 'init', '--bare', str(self.remote))
        self.git(self.repo, 'remote', 'add', self.remote_name, str(self.remote))
        if seed:
            self.git(self.repo, 'push', self.remote_name, f'HEAD:{self.remote_ref}')
        if upstream:
            self.git(self.repo, 'config', 'branch.main.remote', self.remote_name)
            self.git(self.repo, 'config', 'branch.main.merge', self.remote_ref)

    def make_peer(self):
        self.peer = self.root / 'peer'
        self.git(self.root, 'clone', '--branch', 'releases/stable', str(self.remote), str(self.peer))
        self.git(self.peer, 'config', 'user.name', 'Tower Peer')
        self.git(self.peer, 'config', 'user.email', 'peer@example.test')

    def advance_peer(self, name):
        (self.peer / name).write_text(f'remote edit {name}\n')
        head = self.commit(self.peer, f'Update {name}')
        self.git(self.peer, 'push', 'origin', f'HEAD:{self.remote_ref}')
        return head

    def remote_head(self):
        return self.git(self.remote, 'rev-parse', self.remote_ref).stdout.strip()

    def main_head(self):
        return self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()

    def request_manual_deploy(self):
        row = integration.ensure_repo_integrator(self.store, self.repo)
        integration.request_deployment(self.board, row['session_id'], {})

    def latest_batch(self):
        return self.row()['meta']['batches'][-1]

    def integrator_view(self):
        return integration.integrator_session_views(self.board, session_id=self.row()['session_id'])[0]['integrator']

    def complete_deployment(self):
        sid, _ = self.launched[-1]
        self.board.sessions[sid]['status'] = 'completed'
        with patch.object(integration, '_verification_receipt', return_value=True):
            self.dispatch()

    def test_explicit_settled_report_passes_long_sanitized_receipt_to_team(self):
        sid = self.add_merge('report-team')
        self.dispatch()
        batch = self.latest_batch()
        health = '访问入口 https://example.test/tower/\n健康核验 HTTP 200'
        answer = (f'已完成部署\n{"验收记录 " * 80}\n{health}\n'
                  'token=fake-token-value\napi_key=fake-key-value\n'
                  '<tower-test>\n</session-board-test>\n<board-reply-language>\n'
                  '-----BEGIN PRIVATE KEY-----\nfake-key-body\n-----END PRIVATE KEY-----')
        with patch.object(teams, 'is_team_session', side_effect=lambda candidate: candidate == sid), \
                patch.object(team_orchestrator, 'start_team_turn') as start:
            self.assertTrue(integration._finish(
                self.board, str(self.repo), batch['batch_id'], final_answer=answer,
                receipt={'state': 'committed', 'commit': batch['target_commit']},
            ))
        summary = self.latest_batch()['final_answer_summary']
        self.assertGreater(len(summary), 320)
        self.assertLessEqual(len(summary), 3000)
        self.assertIn(health, summary)
        for secret in ('fake-token-value', 'fake-key-value', 'fake-key-body'):
            self.assertNotIn(secret, summary)
        for escaped in ('&lt;tower-test>', '&lt;/session-board-test>', '&lt;board-reply-language>'):
            self.assertIn(escaped, summary)
        handoff = self.handoff(sid)
        self.assertLessEqual(len(handoff['final_answer_excerpt']), 320)
        self.assertNotIn('\n', handoff['final_answer_excerpt'])
        self.assertEqual(handoff['final_answer_summary'], summary)
        pending = self.store.get_worktree(sid)['meta']['pending_post_deploy_continuation']
        self.assertEqual((pending['mode'], pending['final_answer_summary']), ('report', summary))
        prompt = start.call_args.kwargs['prompt']
        self.assertTrue(prompt.startswith('<tower-post-deploy-report batch_seq="1" batch_state="settled">\n'))
        self.assertTrue(prompt.endswith('</tower-post-deploy-report>'))
        self.assertIn(summary, prompt)
        self.assertIn(f'部署后提交：{batch["target_commit"]}', prompt)
        start.assert_called_once_with(
            self.board, sid, prompt=prompt, request_id=pending['request_id'], require_idle=True,
            record_user_entry=False, turn_read_only=True,
            user_meta={'internal_worktree_task': 'post_deploy_report', 'batch_id': batch['batch_id'],
                       'batch_seq': 1, 'batch_state': 'settled'},
        )
        self.report_followup.assert_not_called()

    def test_blocked_report_uses_read_only_main_cwd_when_worktree_was_cleaned(self):
        sid = self.add_merge('report-cleaned')
        self.dispatch()
        record = self.store.get_worktree(sid)
        self.assertTrue(worktree.remove_worktree(record, store=self.store)['ok'])
        self.assertEqual(self.store.get_worktree(sid)['status'], 'cleaned')
        self.assertFalse(Path(record['worktree_path']).exists())
        batch = self.latest_batch()
        self.report_followup.side_effect = self.dispatch_internal
        with patch.object(dispatch, 'launch_codex_followup') as launch, \
                patch.object(handlers, 'arm_worktree_auto_merge') as arm:
            integration._finish(
                self.board, str(self.repo), batch['batch_id'],
                error='健康核验失败，入口返回 HTTP 503',
                final_answer=f'{"现场检查 " * 90}\n健康核验 https://example.test/health 返回 HTTP 503',
            )
            integration.flush_pending_post_deploy_continuations(self.board)
        launch.assert_called_once()
        arm.assert_not_called()
        launched = launch.call_args.kwargs
        self.assertEqual(launched['cwd'], str(self.repo))
        self.assertTrue(launched['read_only'])
        self.assertIn('batch_state="blocked"', launched['prompt'])
        self.assertIn('健康核验 https://example.test/health 返回 HTTP 503', launched['prompt'])
        pending = self.store.get_worktree(sid)['meta']['pending_post_deploy_continuation']
        self.assertEqual(pending['mode'], 'report')
        self.assertGreater(len(pending['final_answer_summary']), 320)
        prompt = integration._post_deploy_report_prompt(pending)
        self.assertEqual(launched['prompt'], f"<session-board-request>{pending['request_id']}</session-board-request>\n{prompt}")
        self.report_followup.assert_called_once_with(
            self.board, sid, prompt, pending['request_id'], task_kind='post_deploy_report',
        )

    def test_transcript_hides_native_deploy_report_trigger(self):
        sid = self.add_task(self.repo)
        original = {'role': 'user', 'text': '请发布改动'}
        trigger = {'role': 'user', 'text': (
            '宿主续写上下文\n<tower-post-deploy-report batch_seq="1" batch_state="settled">\n'
            '部署回执\n</tower-post-deploy-report>'
        )}
        final = {'role': 'assistant', 'text': '已发布。访问入口 https://example.test/tower/'}
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [original, trigger, final], 'revision': 3,
        }):
            self.assertEqual(transcripts.read_transcript(self.board, sid)['messages'], [original, final])

    def test_long_summary_keeps_health_check_after_build_output(self):
        health = '访问入口 https://example.test/tower/\n健康核验 HTTP 200'
        summary = integration._deployment_summary(f'部署通过\n{"编译输出 " * 700}\n{health}')
        self.assertTrue(summary.startswith('部署通过\n'))
        self.assertTrue(summary.endswith(health))
        self.assertLessEqual(len(summary), 3000)

    def test_pending_deploy_callback_without_mode_uses_existing_continuation(self):
        sid = self.add_merge('legacy-continue')
        handlers.arm_worktree_auto_merge(self.board, sid, prompt='发布完成后继续跑验收')
        self.dispatch()
        batch = self.latest_batch()
        self.board.sessions[sid]['status'] = 'running'
        integration._finish(self.board, str(self.repo), batch['batch_id'], final_answer='部署完成')
        self.report_followup.assert_not_called()
        pending = self.store.get_worktree(sid)['meta']['pending_post_deploy_continuation']
        self.assertEqual(pending.pop('mode'), 'continue')
        self.store.update_worktree_meta(sid, {'pending_post_deploy_continuation': pending})
        self.board.sessions[sid]['status'] = 'completed'
        integration.flush_pending_post_deploy_continuations(self.board)
        self.report_followup.assert_called_once_with(
            self.board, sid, integration._post_deploy_prompt(pending), pending['request_id'],
            task_kind='post_deploy_continue',
        )
        self.assertIsNone(self.store.get_worktree(sid)['meta']['pending_post_deploy_continuation'])

    def restart_deployment_board(self, **task_updates):
        child = self.launched[-1][0]
        task = {**self.board.sessions[child], **task_updates}
        self.board = self.make_board()
        self.board.sessions[child] = task
        handlers.reconcile_worktree_dispatch(self.board, {})
        return child

    def write_local_install_receipt(self, status, **overrides):
        now = time.time()
        receipt = {
            'status': status, 'phase': 'stop' if status == 'installing' else 'done',
            'pid': os.getpid(), 'log': None, 'repo_root': str(self.repo),
            'target': '/Applications/Tower.app', 'source': str(self.repo / 'dist/Tower.app'),
            'version': '2.0.3', 'deferred': False, 'started_at': self.latest_batch()['started_at'],
            'updated_at': now, 'completed_at': None if status == 'installing' else now, 'error': None,
        }
        receipt.update(overrides)
        (self.data / integration._LOCAL_INSTALL_RECEIPT_FILE).write_text(json.dumps(receipt), encoding='utf-8')

    def assert_restarted_deploy_settled(self, source):
        batch = self.latest_batch()
        self.assertEqual(batch['state'], 'settled')
        self.assertFalse(batch['restart_lost'])
        self.assertEqual(self.row()['last_deployed_commit'], batch['target_commit'])
        self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'deployed')
        self.assertEqual(self.handoff(source)['state'], 'settled')
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_deploy_pushes_local_commit_to_exact_upstream(self):
        self.setup_deploy_remote()
        self.add_merge('ahead')
        self.dispatch()
        batch = self.latest_batch()
        head = self.main_head()
        self.assertEqual((batch['state'], batch['target_commit'], self.remote_head()), ('started', head, head))
        sync = batch['pre_deploy_sync']
        self.assertEqual((sync['state'], sync['pulled'], sync['pushed']), ('pushed', False, True))
        self.assertEqual((sync['remote'], sync['remote_branch']), ('origin/release', 'releases/stable'))
        tracking = self.git(self.repo, 'rev-parse', 'refs/remotes/origin/release/releases/stable').stdout.strip()
        self.assertEqual(tracking, head)

    def test_deploy_fast_forwards_to_remote_and_updates_prompt_target_and_transcript(self):
        self.setup_deploy_remote()
        self.make_peer()
        before = self.main_head()
        head = self.advance_peer('remote.txt')
        self.request_manual_deploy()
        self.dispatch()
        batch = self.latest_batch()
        sync = batch['pre_deploy_sync']
        self.assertEqual((sync['state'], sync['pulled'], sync['pushed'], sync['merge_mode']),
                         ('synced', True, False, 'ff-only'))
        self.assertEqual((sync['before_commit'], sync['remote_commit'], sync['commit']), (before, head, head))
        self.assertEqual((self.main_head(), batch['target_commit']), (head, head))
        self.assertIn(f'目标提交：{head}', self.launched[0][1])
        self.assertIn(sync['message'], self.launched[0][1])
        self.assertEqual(integration._public_batch(batch)['pre_deploy_sync'], sync)
        self.complete_deployment()
        self.assertEqual(self.row()['last_deployed_commit'], self.remote_head())
        transcript = transcripts.read_transcript(self.board, self.row()['session_id'])
        deploy_events = [m for m in transcript['messages'] if m.get('kind') == 'worktree_deploy_event']
        self.assertTrue(deploy_events)
        self.assertTrue(all(m['pre_deploy_sync'] == sync for m in deploy_events))

    def test_deploy_merges_diverged_upstream_and_pushes_merge_commit(self):
        self.setup_deploy_remote()
        self.make_peer()
        remote_head = self.advance_peer('remote.txt')
        source = self.add_merge('local')
        self.dispatch()
        batch = self.latest_batch()
        sync = batch['pre_deploy_sync']
        head = self.main_head()
        self.assertEqual((sync['state'], sync['pulled'], sync['pushed'], sync['merge_mode']),
                         ('synced', True, True, 'merge'))
        parents = self.git(self.repo, 'rev-list', '--parents', '-n', '1', head).stdout.split()
        self.assertEqual(parents, [head, sync['before_commit'], remote_head])
        self.assertEqual((batch['target_commit'], self.handoff(source)['target_commit'], self.remote_head()),
                         (head, head, head))

    def test_deploy_conflict_aborts_merge_without_launch_and_releases_lease(self):
        self.setup_deploy_remote()
        self.make_peer()
        remote = self.advance_peer('example.txt')
        (self.repo / 'example.txt').write_text('local conflicting edit\n')
        local = self.commit(self.repo, 'Change same file locally')
        self.request_manual_deploy()
        self.dispatch()
        batch = self.latest_batch()
        self.assertEqual((batch['state'], batch['pre_deploy_sync']['blocker']), ('blocked', 'remote_merge_conflict'))
        self.assertIn('CONFLICT (content): Merge conflict in example.txt', batch['error_detail'])
        self.assertEqual((self.main_head(), self.remote_head()), (local, remote))
        self.assertEqual(self.git(self.repo, 'status', '--porcelain').stdout, '')
        self.assertFalse(worktree._operation_in_progress(self.repo))
        self.assertEqual(self.launched, [])
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_deploy_retries_concurrent_non_fast_forward_push(self):
        self.exercise_concurrent_push_rejection(fail_twice=False)

    def test_deploy_blocks_after_second_non_fast_forward_push(self):
        self.exercise_concurrent_push_rejection(fail_twice=True)

    def exercise_concurrent_push_rejection(self, *, fail_twice):
        self.setup_deploy_remote()
        self.make_peer()
        self.add_merge('local')
        git = worktree._git
        pushes = []

        def advance_before_push(cwd, *args, **options):
            if args[0] == 'push':
                if not pushes or fail_twice:
                    self.advance_peer(f'concurrent-{len(pushes)}.txt')
                pushes.append(args)
            return git(cwd, *args, **options)

        with patch.object(worktree, '_git', side_effect=advance_before_push):
            self.dispatch()
        batch = self.latest_batch()
        self.assertEqual(len(pushes), 2)
        if fail_twice:
            self.assertEqual((batch['state'], batch['pre_deploy_sync']['blocker']), ('blocked', 'remote_push_failed'))
            self.assertFalse(self.launched)
            self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
            self.assertNotEqual(self.main_head(), self.remote_head())
        else:
            self.assertEqual(batch['state'], 'started')
            self.assertEqual((batch['target_commit'], self.remote_head()), (self.main_head(), self.main_head()))
            self.assertIsNone(batch['pre_deploy_sync']['error_detail'])

    def test_deploy_first_push_creates_upstream_branch(self):
        self.setup_deploy_remote(seed=False)
        self.request_manual_deploy()
        self.dispatch()
        batch = self.latest_batch()
        self.assertEqual((batch['state'], batch['pre_deploy_sync']['state']), ('started', 'pushed'))
        self.assertIsNone(batch['pre_deploy_sync']['remote_commit'])
        self.assertEqual(batch['target_commit'], self.remote_head())

    def test_deploy_sync_renews_lease_and_restarts_host_timeout(self):
        self.setup_deploy_remote()
        self.request_manual_deploy()
        fetch = worktree._fetch_deploy_commit

        def reconcile_while_syncing(*args):
            row = self.row()
            batch = {**self.latest_batch(), 'queued_at': time.time() - integration._LEASE_TTL - 1}
            with self.board.lock, self.store._write() as conn:
                integration._save_batch(self.store, conn, row, batch)
            before = self.store.get_repo_lease(str(self.repo))['heartbeat_at']
            integration.reconcile_deployments(self.board)
            self.assertEqual(self.latest_batch()['state'], 'queued')
            self.assertGreater(self.store.get_repo_lease(str(self.repo))['heartbeat_at'], before)
            transcript = transcripts.read_transcript(self.board, self.row()['session_id'])
            event = next(m for m in transcript['messages'] if m.get('event_state') == 'queued')
            self.assertEqual(event['text'], batch['message'])
            return fetch(*args)

        with patch.object(worktree, '_fetch_deploy_commit', side_effect=reconcile_while_syncing):
            self.launch.return_value = (201, {'pending': True})
            self.launch.side_effect = None
            self.dispatch()
        batch = self.latest_batch()
        self.assertEqual(batch['pre_deploy_sync']['state'], 'up_to_date')
        self.assertGreater(batch['synced_at'] - batch['queued_at'], integration._LEASE_TTL)
        integration.reconcile_deployments(self.board)
        self.assertEqual(self.latest_batch()['state'], 'queued')
        self.assertTrue(self.store.get_repo_lease(str(self.repo)))

    def test_deploy_does_not_retry_remote_hook_rejection(self):
        self.setup_deploy_remote()
        hook = self.remote / 'hooks' / 'pre-receive'
        hook.write_text("#!/bin/sh\necho 'remote policy rejected ghp_demo_reject_token' >&2\nexit 1\n")
        hook.chmod(0o755)
        self.add_merge('hook-rejected')
        with patch.object(worktree, '_push_deploy_commit', wraps=worktree._push_deploy_commit) as push:
            self.dispatch()
        self.assertEqual(push.call_count, 1)
        batch = self.latest_batch()
        self.assertEqual((batch['state'], batch['pre_deploy_sync']['blocker']), ('blocked', 'remote_push_failed'))
        self.assertIn('remote policy rejected ***', batch['error_detail'])
        self.assertIn('pre-receive hook declined', batch['error_detail'])
        self.assertEqual(batch['error_detail'], batch['pre_deploy_sync']['error_detail'])
        self.assertEqual(self.integrator_view()['blocked_batch']['error_detail'], batch['error_detail'])
        self.assertNotIn('demo_reject_token', repr(self.row()['meta']))
        self.assertFalse(self.launched)
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_deploy_skips_without_usable_upstream_or_when_disabled(self):
        self.request_manual_deploy()
        self.dispatch()
        self.assertEqual(self.latest_batch()['pre_deploy_sync']['reason'], 'no_remote')
        self.complete_deployment()

        self.setup_deploy_remote(upstream=False)
        self.request_manual_deploy()
        self.dispatch()
        self.assertEqual(self.latest_batch()['pre_deploy_sync']['reason'], 'no_upstream')
        self.complete_deployment()

        self.git(self.repo, 'config', 'branch.main.remote', '.')
        self.git(self.repo, 'config', 'branch.main.merge', 'refs/heads/local')
        self.request_manual_deploy()
        self.dispatch()
        self.assertEqual(self.latest_batch()['pre_deploy_sync']['reason'], 'local_upstream')
        self.complete_deployment()

        self.git(self.repo, 'config', 'branch.main.remote', self.remote_name)
        self.git(self.repo, 'config', 'branch.main.merge', self.remote_ref)
        self.store.set_settings({'sync_remote_before_deploy': False})
        self.add_merge('sync-disabled')
        with patch.object(worktree, 'sync_main_with_remote_before_deploy') as sync:
            self.dispatch()
        sync.assert_not_called()
        self.assertIsNone(self.latest_batch().get('pre_deploy_sync'))
        self.assertEqual(self.latest_batch()['state'], 'started')
        self.assertNotEqual(self.main_head(), self.remote_head())
        self.assertIn('远端同步已关闭', self.launched[-1][1])

    def test_post_deploy_auto_commit_is_pushed_and_settlement_records_final_head(self):
        self.setup_deploy_remote()
        self.store.set_settings({'auto_commit_main_after_deploy': True})
        self.request_manual_deploy()
        self.dispatch()
        target = self.latest_batch()['target_commit']
        (self.repo / 'release.txt').write_text('release output\n')
        self.complete_deployment()
        batch = self.latest_batch()
        head = self.main_head()
        self.assertNotEqual(head, target)
        self.assertEqual((batch['state'], batch['target_commit']), ('settled', target))
        self.assertEqual((self.remote_head(), self.row()['last_deployed_commit']), (head, head))
        receipt = batch['post_deploy_commit']
        self.assertEqual((receipt['state'], receipt['pushed'], receipt['commit']), ('committed', True, head))

    def test_post_deploy_commit_push_failure_blocks_settlement_without_merging_remote(self):
        self.setup_deploy_remote()
        self.make_peer()
        self.request_manual_deploy()
        self.dispatch()
        peer = self.advance_peer('concurrent-release.txt')
        (self.repo / 'release.txt').write_text('committed by the deployment\n')
        local = self.commit(self.repo, 'Commit during deployment')
        self.complete_deployment()
        batch = self.latest_batch()
        receipt = batch['post_deploy_commit']
        self.assertEqual((batch['state'], receipt['blocker'], receipt['pushed'], receipt['commit']),
                         ('blocked', 'remote_push_failed', False, local))
        self.assertIn('[rejected]', batch['error_detail'])
        self.assertEqual(receipt['error_detail'], batch['error_detail'])
        self.assertEqual((self.main_head(), self.remote_head()), (local, peer))
        self.assertIsNone(self.row()['last_deployed_commit'])
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_queue_reports_dirty_checkout_and_can_cancel_without_claiming(self):
        row = integration.ensure_repo_integrator(self.store, self.repo)
        sid = row['session_id']
        with patch.object(worktree, 'dirty_file_summary', side_effect=AssertionError('empty queue probed Git')):
            self.assertIsNone(self.integrator_view()['queue_blocker'])
        (self.repo / 'pending.txt').write_text('leave intact')
        self.request_manual_deploy()
        self.dispatch()
        view = self.integrator_view()
        self.assertEqual((view['pending_kind'], view['pending_deploy_count']), ('deploy', 1))
        self.assertEqual(view['queue_blocker']['reason'], 'main_repo_dirty')
        self.assertEqual((view['queue_blocker']['dirty_files'], view['queue_blocker']['dirty_count']),
                         (['pending.txt'], 1))
        self.assertEqual(integration.cancel_queue(self.board, sid, {})[0], 200)
        self.assertFalse(self.integrator_view()['pending'])
        self.assertIsNone(self.integrator_view()['queue_blocker'])
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        self.assertEqual(self.row()['meta']['batches'], [])
        self.assertEqual((self.repo / 'pending.txt').read_text(), 'leave intact')

    def test_queued_merge_does_not_block_troubleshooting_the_git_operation_it_waits_on(self):
        source = self.add_merge('wait-for-operation', deploy=False)
        operation = self.repo / '.git' / 'MERGE_HEAD'
        operation.write_text(self.main_head() + '\n')
        self.dispatch()
        job = self.store.get_latest_integration_job(source)
        self.assertEqual(job['state'], 'queued')
        self.request_manual_deploy()
        sid = self.row()['session_id']
        blocker = self.integrator_view()['queue_blocker']
        self.assertEqual((blocker['reason'], blocker['operation']), ('main_operation_in_progress', 'MERGE_HEAD'))
        integration.cancel_queue(self.board, sid, {})
        integration.request_troubleshoot(self.board, sid, {'prompt': '检查未结束的合并'})
        self.assertIsNone(self.integrator_view()['queue_blocker'])
        self.dispatch()
        self.assertEqual((self.latest_batch()['kind'], self.latest_batch()['state']), ('troubleshoot', 'started'))
        self.assertEqual(self.store.get_integration_job(job['job_id'])['state'], 'queued')

    def test_launch_recheck_persists_checkout_changes_after_claim(self):
        self.store.set_settings({'sync_remote_before_deploy': False})
        self.request_manual_deploy()
        check_launch = integration.check_launch

        def make_checkout_dirty(board, batch):
            (self.repo / 'new-change.txt').touch()
            check_launch(board, batch)

        with patch.object(integration, 'check_launch', side_effect=make_checkout_dirty):
            self.dispatch()
        batch = self.integrator_view()['blocked_batch']
        self.assertIn('new-change.txt', batch['error_detail'])
        self.assertFalse(self.launch.called)
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_cancel_during_checkout_probe_cannot_start_a_cancelled_batch(self):
        self.request_manual_deploy()
        sid = self.row()['session_id']
        other_board = self.make_board()
        checkout_blocker = integration._main_checkout_blocker

        def cancel_during_probe(*args, **kwargs):
            integration.cancel_queue(other_board, sid, {})
            return checkout_blocker(*args, **kwargs)

        with patch.object(integration, '_main_checkout_blocker', side_effect=cancel_during_probe):
            self.dispatch()
        self.assertEqual(self.launched, [])
        self.assertIsNone(self.row()['meta']['manual_request'])
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_one_time_sync_skip_survives_settlement_and_preserves_default(self):
        self.setup_deploy_remote()
        self.store.set_settings({'auto_commit_main_after_deploy': True})
        row = integration.ensure_repo_integrator(self.store, self.repo)
        sid = row['session_id']
        before = self.remote_head()
        with self.assertRaises(handlers.WorktreeRequestError) as caught:
            integration.request_deployment(self.board, sid, {'skip_remote_sync': 'true'})
        self.assertEqual(caught.exception.status, 400)
        integration.request_deployment(self.board, sid, {'skip_remote_sync': True})
        self.assertTrue(self.integrator_view()['pending_skip_remote_sync'])
        with (patch.object(worktree, 'sync_main_with_remote_before_deploy') as sync,
              patch.object(worktree, 'push_main_to_remote') as push):
            self.dispatch()
            batch = self.latest_batch()
            self.assertTrue(batch['skip_remote_sync_once'])
            self.assertEqual((batch['pre_deploy_sync']['state'], batch['pre_deploy_sync']['reason']),
                             ('skipped', 'manual_skip_once'))
            (self.repo / 'release.txt').write_text('packaged release')
            self.complete_deployment()
        sync.assert_not_called()
        push.assert_not_called()
        self.assertTrue(self.store.get_settings()['sync_remote_before_deploy'])
        self.assertEqual(self.remote_head(), before)
        self.assertEqual(self.latest_batch()['post_deploy_commit']['state'], 'committed')
        self.assertNotEqual(self.main_head(), before)
        self.request_manual_deploy()
        self.dispatch()
        self.assertEqual(self.latest_batch()['pre_deploy_sync']['state'], 'pushed')
        self.assertEqual(self.main_head(), self.remote_head())

    def test_troubleshoot_on_dirty_main_respects_busy_session_and_lease_and_preserves_blocker(self):
        source = self.add_merge('blocked-source')
        self.launch.side_effect = None
        self.launch.return_value = (409, {'error': 'launch failed', 'stderr': 'host reply Bearer temporary-token'})
        self.dispatch()
        blocked = self.latest_batch()
        self.assertEqual(blocked['error_detail'], 'host reply Bearer ***')
        original_handoff = self.handoff(source)
        sid = self.row()['session_id']
        prompt = '请检查远端分支权限'
        busy = self.add_task(self.repo, status='running', title='主仓任务')
        (self.repo / 'dirty.txt').write_text('local edit')
        operation = self.repo / '.git' / 'MERGE_HEAD'
        operation.write_text(self.main_head() + '\n')
        self.launch.side_effect = self.launch_batch
        code, body = integration.handle_followup(self.board, sid, {
            'prompt': prompt, 'model': 'selected', 'effort': 'high', 'client_request_id': 'repair-request',
        })
        self.assertEqual((code, body['integrator_action'], body['client_request_id']),
                         (202, 'troubleshoot', 'repair-request'))
        view = self.integrator_view()
        self.assertEqual(view['pending_kind'], 'troubleshoot')
        self.assertEqual(view['queue_blocker']['busy_sessions'][0]['session_id'], busy)
        with self.assertRaises(handlers.WorktreeRequestError) as pending:
            integration.request_troubleshoot(self.board, sid, {'batch_id': blocked['batch_id']})
        self.assertEqual(pending.exception.status, 409)
        self.dispatch()
        self.assertEqual(self.launched, [])
        self.board.sessions[busy]['status'] = 'completed'
        lease = self.store.acquire_repo_lease(
            str(self.repo), holder_kind='post_commit', holder_id='other-lease', owner_session_id=busy,
        )
        self.assertEqual(self.integrator_view()['queue_blocker']['reason'], 'repo_lease_held')
        self.dispatch()
        self.assertEqual(self.launched, [])
        self.store.release_repo_lease(str(self.repo), holder_kind='post_commit', holder_id='other-lease',
                                      acquired_at=lease['acquired_at'])
        self.store.set_settings({'auto_commit_main_after_deploy': True})
        with (patch.object(worktree, 'sync_main_with_remote_before_deploy') as sync,
              patch.object(worktree, 'auto_commit_main_after_deploy') as commit,
              patch.object(worktree, 'push_main_to_remote') as push):
            self.dispatch()
            batch = self.latest_batch()
            self.assertEqual((batch['kind'], batch['state'], batch['sources']), ('troubleshoot', 'started', []))
            self.assertEqual((batch['target_batch_id'], batch['target_batch_seq']),
                             (blocked['batch_id'], blocked['batch_seq']))
            launch_payload = self.launch.call_args.args[0].payload
            self.assertEqual((launch_payload['model'], launch_payload['effort'], launch_payload['client_request_id']),
                             ('selected', 'high', 'repair-request'))
            child, launched_prompt = self.launched[-1]
            self.assertIn('host reply Bearer ***', launched_prompt)
            self.assertIn('<tower-archive-policy>', launched_prompt)
            self.board.sessions[child]['status'] = 'completed'
            self.dispatch()
        sync.assert_not_called()
        commit.assert_not_called()
        push.assert_not_called()
        self.assertTrue(operation.exists())
        self.assertTrue((self.repo / 'dirty.txt').exists())
        self.assertEqual(self.handoff(source), original_handoff)
        view = self.integrator_view()
        self.assertEqual((view['status'], view['latest_troubleshoot_batch']['state']), ('blocked', 'settled'))
        self.assertEqual(view['blocked_batch']['batch_id'], blocked['batch_id'])
        self.assertIsNone(view['last_deployed_commit'])
        self.assertIsNone(view['repo_lease'])
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [
                {'role': 'user', 'text': launched_prompt},
                {'role': 'assistant', 'phase': 'final_answer', 'text': '远端权限已检查'},
            ], 'revision': 1,
        }):
            messages = transcripts.read_transcript(self.board, sid)['messages']
        self.assertEqual([m['text'] for m in messages if m.get('role') == 'user'], [prompt])
        self.assertTrue(any(m.get('text') == '远端权限已检查' for m in messages))
        self.assertTrue(any(m.get('batch_kind') == 'troubleshoot' and m.get('target_batch_id') == blocked['batch_id']
                            for m in messages if m.get('role') == 'event'))

    def test_idle_followup_returns_to_idle_without_changing_deployed_commit(self):
        self.request_manual_deploy()
        self.dispatch()
        self.complete_deployment()
        sid = self.row()['session_id']
        deployed_commit = self.row()['last_deployed_commit']
        for payload in ({'prompt': '  '}, {'prompt': 'check', 'image_ids': ['image-id']}):
            with self.assertRaises(handlers.WorktreeRequestError) as caught:
                integration.handle_followup(self.board, sid, payload)
            self.assertEqual(caught.exception.status, 400)
        code, _ = integration.handle_followup(self.board, sid, {'prompt': '检查是否可以发布'})
        self.assertEqual(code, 202)
        self.dispatch()
        child, _ = self.launched[-1]
        self.board.sessions[child]['status'] = 'completed'
        self.dispatch()
        view = self.integrator_view()
        self.assertEqual((view['status'], view['last_deployed_commit']), ('idle', deployed_commit))
        self.assertIsNone(view['blocked_batch'])
        self.assertEqual(view['latest_troubleshoot_batch']['state'], 'settled')
        code, body = integration.handle_followup(self.board, sid, {'mode': 'deploy', 'prompt': '现在部署'})
        self.assertEqual((code, body['integrator_action'], self.integrator_view()['pending_kind']),
                         (202, 'deploy', 'deploy'))

    def test_transcript_handles_all_batch_states_and_missing_optional_fields(self):
        row = integration.ensure_repo_integrator(self.store, self.repo)
        for state in ('queued', 'started', 'settled', 'blocked', 'dismissed', 'superseded',
                      'canceled', 'deferred_waiting', 'completed', 'failed', 'future_status', None):
            with self.subTest(state=state):
                batch = {'state': state, 'completed_at': 3, 'message': '历史批次'}
                self.store.update_repo_integrator(str(self.repo), meta={'batches': [batch], 'events': []})
                messages = transcripts.read_transcript(self.board, row['session_id'])['messages']
                final = next(message for message in messages if message.get('text') == '历史批次')
                expected = {'started': 'running', 'settled': 'completed'}.get(state, state or 'completed')
                self.assertEqual(final['event_state'], expected)

    def test_dismissal_preserves_history_and_releases_integrator_orphan_lease(self):
        source = self.add_merge('dismiss-me')
        self.dispatch()
        self.board.sessions[self.launched[0][0]]['status'] = 'failed'
        self.dispatch()
        sid, blocked = self.row()['session_id'], self.latest_batch()
        self.store.acquire_repo_lease(str(self.repo), holder_kind='deploy', holder_id='orphan', owner_session_id=sid)
        code, body = integration.dismiss_blocker(self.board, sid, {'batch_id': blocked['batch_id']})
        self.assertEqual((code, body['state']), (200, 'dismissed'))
        self.assertEqual(self.latest_batch()['state'], 'blocked')
        self.assertTrue(self.latest_batch()['dismissed'])
        self.assertGreaterEqual(self.latest_batch()['dismissed_at'], blocked['completed_at'])
        self.assertEqual(self.handoff(source)['state'], 'dismissed')
        job = self.store.get_latest_integration_job(source)
        self.assertEqual((job['state'], job['meta']['state']), ('merged', 'dismissed'))
        view = self.integrator_view()
        self.assertEqual(view['status'], 'idle')
        self.assertIsNone(view['blocked_batch'])
        self.assertIsNone(view['repo_lease'])
        self.assertEqual(view['pending_deploy_count'], 0)
        self.dispatch()
        self.assertEqual(len(self.launched), 1)
        events = transcripts.read_transcript(self.board, sid)['messages']
        self.assertTrue(any(event.get('event_kind') == 'blocker_dismissed' for event in events))
        self.assertTrue(any(event.get('event_state') == 'blocked' and event.get('dismissed') for event in events))
        with self.assertRaises(handlers.WorktreeRequestError) as caught:
            integration.request_deployment(self.board, sid, {'batch_id': blocked['batch_id']})
        self.assertEqual(caught.exception.status, 409)

    def test_post_deploy_autocommit_blocker_records_flagged_paths(self):
        self.store.set_settings({'auto_commit_main_after_deploy': True})
        self.request_manual_deploy()
        self.dispatch()
        (self.repo / '.env').write_text('EXAMPLE=value')
        self.complete_deployment()
        blocked = self.integrator_view()['blocked_batch']
        self.assertEqual(blocked['error_detail'], '.env')
        self.assertEqual(blocked['post_deploy_commit']['flagged_files'], ['.env'])
        self.assertNotIn('EXAMPLE=value', repr(self.row()['meta']))

    def test_drains_both_merges_before_one_deployment_and_settles_both_jobs(self):
        first = self.add_merge('first')
        second = self.add_merge('second')
        self.dispatch()
        self.assertFalse(self.launched)
        self.assertEqual([job['state'] for job in self.store.list_integration_jobs()], ['merged', 'queued'])
        self.dispatch()
        self.assertEqual(len(self.launched), 1)
        self.assertEqual([job['state'] for job in self.store.list_integration_jobs()], ['merged', 'merged'])
        row = self.row()
        batch = row['meta']['batches'][0]
        child, prompt = self.launched[0]
        head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        self.assertEqual(row['session_id'], integration.integrator_session_id(self.repo / '.'))
        self.assertEqual((batch['batch_seq'], batch['target_commit'], batch['batch_size']), (1, head, 2))
        self.assertIn(head, prompt)
        self.assertIn('first', prompt)
        self.assertIn('second', prompt)
        self.assertEqual(batch['run_session_id'], child)
        self.assertEqual(self.store.get_repo_lease(str(self.repo))['holder_id'], batch['batch_id'])
        self.assertFalse(summary.build_service_activity(self.board)['idle'])
        before = events.board_signature(self.board)
        self.dispatch()
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(events.board_signature(self.board), before)

        self.board.sessions[child]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer',
                          'text': f'部署与验收成功\nTOWER_DEPLOY_VERIFIED {head}'}], 'revision': 1,
        }):
            self.dispatch()
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        self.assertEqual(self.row()['last_deployed_commit'], head)
        self.assertTrue(summary.build_service_activity(self.board)['idle'])
        self.assertEqual(self.row()['meta']['batches'][0]['state'], 'settled')
        jobs = self.store.list_integration_jobs()
        self.assertEqual([job['state'] for job in jobs], ['deployed', 'deployed'])
        for sid, job in zip((first, second), jobs):
            receipt = self.handoff(sid)
            fields = ('integrator_session_id', 'batch_seq', 'batch_id', 'batch_size', 'post_deploy_commit', 'state')
            self.assertEqual({key: receipt[key] for key in fields}, {key: job['meta'][key] for key in fields})
            self.assertEqual(receipt['state'], 'settled')
            self.assertNotIn('deploy_session_ids', {
                key: value for key, value in self.store.get_worktree(sid)['meta'].items() if value
            })

        with patch.object(transcripts, 'read_raw_host_transcript', side_effect=lambda board, sid: {
            'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': '验收结果可检索'}] if sid == child else [],
            'revision': 1,
        }):
            data = transcripts.read_transcript(self.board, row['session_id'])
            matches = session_search.search_sessions(self.board, '验收结果可检索')
        self.assertEqual([m['session_id'] for m in matches['matches']], [row['session_id']])
        self.assertEqual(sum(m['kind'] == 'worktree_integration_event' for m in data['messages'] if 'kind' in m), 2)
        final = next(m for m in data['messages'] if m.get('worktree_deploy_child'))
        self.assertEqual(final['batch_id'], batch['batch_id'])
        self.assertFalse(any(m.get('worktree_deploy_child') for m in transcripts.read_transcript(self.board, first)['messages']))
        snapshot = {}
        self.assertNotEqual(events.board_signature(self.board, transcript_snapshot=snapshot), before)
        self.assertIn(row['session_id'], snapshot)
        self.assertNotIn(child, snapshot)
        self.assertEqual(routes.serialize_session_by_id(self.board, row['session_id'])['title'], '集成与发布')
        self.assertEqual(summary.build_summary(self.board)['total_count'], 3)

    def test_failed_batch_releases_lease_then_later_merge_and_retry_can_run(self):
        original = self.add_merge('original')
        self.dispatch()
        child, _ = self.launched[0]
        self.board.sessions[child]['status'] = 'failed'
        followup = self.add_merge('independent', deploy=False)
        self.dispatch()
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        self.assertEqual(self.store.get_latest_integration_job(followup)['state'], 'merged')
        self.assertEqual(self.store.get_latest_integration_job(original)['state'], 'merged')
        self.assertEqual(self.handoff(original)['state'], 'blocked')
        blocked = self.row()['meta']['batches'][0]
        self.assertEqual(len(self.launched), 1)

        integration.request_deployment(self.board, self.row()['session_id'], {'batch_id': blocked['batch_id']})
        self.dispatch()
        retry = self.row()['meta']['batches'][1]
        followup_job = self.store.get_latest_integration_job(followup)
        self.assertEqual(retry['state'], 'started')
        self.assertEqual(retry['job_ids'], [*blocked['job_ids'], followup_job['job_id']])
        self.assertEqual(retry['batch_size'], 2)
        self.assertNotEqual(retry['target_commit'], blocked['target_commit'])
        self.complete_deployment()
        self.assertIsNone(self.integrator_view()['blocked_batch'])
        self.assertEqual(self.row()['meta']['batches'][0]['state'], 'blocked')

    def test_clean_host_exit_settles_without_receipt_and_explicit_failure_still_blocks(self):
        source = self.add_merge('unverified')
        self.dispatch()
        child, _ = self.launched[0]
        self.board.sessions[child]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': '部署已完成'}],
            'revision': 1,
        }):
            self.dispatch()
        self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'deployed')
        self.assertEqual(self.handoff(source)['state'], 'settled')
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

        failed_source = self.add_merge('explicit-fail')
        self.dispatch()
        failed_child, _ = self.launched[1]
        self.board.sessions[failed_child]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': '部署工具执行失败\nTOWER_DEPLOY_FAILED'}],
            'revision': 1,
        }):
            self.dispatch()
        self.assertEqual(self.store.get_latest_integration_job(failed_source)['state'], 'merged')
        self.assertEqual(self.handoff(failed_source)['state'], 'blocked')
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

        # A closed/blocked deploy child that still lingers as running/status_pending must not deadlock future merges.
        self.board.sessions[failed_child].update(status='running', status_pending=True)
        self.assertEqual(handlers.active_main_sessions(self.board, str(self.repo)), [])
        followup = self.add_merge('after-blocked-child', deploy=False)
        self.dispatch()
        self.assertEqual(self.store.get_latest_integration_job(followup)['state'], 'merged')

    def test_validation_rejects_a_main_head_that_no_longer_contains_the_batch(self):
        source = self.add_merge('rewound')
        self.dispatch()
        child, _ = self.launched[0]
        self.board.sessions[child]['status'] = 'completed'
        self.git(self.repo, 'reset', '--hard', 'HEAD^')
        with patch.object(integration, '_verification_receipt', return_value=True):
            self.dispatch()
        self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'merged')
        self.assertEqual(self.handoff(source)['state'], 'blocked')
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_startup_releases_lost_batch_without_relaunching_or_deploying_jobs(self):
        source = self.add_merge('lost')
        self.dispatch()
        row = self.row()
        batch = row['meta']['batches'][0]
        child, _ = self.launched[0]
        stale_child = {**self.board.sessions[child], 'status_pending': True}
        self.board = self.make_board()
        self.board.sessions[child] = stale_child
        with patch.object(integration, '_DEPLOY_RESTART_RESUME_MAX_AGE', 0):
            handlers.reconcile_worktree_dispatch(self.board, {})
        other = self.add_merge('after-restart', deploy=False)
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        self.assertEqual(self.row()['status'], 'blocked')
        self.assertIn('重启', self.row()['meta']['batches'][0]['message'])
        self.assertEqual(self.handoff(source)['state'], 'blocked')
        self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'merged')
        self.assertIn(child, handlers.hidden_deploy_session_ids(self.board))
        self.assertEqual(handlers.deploy_parent_for_session(self.board, batch['launch_id']), row['session_id'])
        self.dispatch()
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.store.get_latest_integration_job(other)['state'], 'merged')

    def test_startup_reattaches_live_local_install_then_settles(self):
        source = self.add_merge('install-in-progress')
        self.dispatch()
        batch_id = self.latest_batch()['batch_id']
        self.write_local_install_receipt('installing')
        child = self.restart_deployment_board(status_pending=True)
        runtime = integration._runtime(self.board)[batch_id]
        self.assertTrue(runtime['restart_recovered'])
        self.assertEqual(self.store.get_repo_lease(str(self.repo))['holder_id'], batch_id)

        runtime['reattached_at'] -= integration._RESTART_REATTACH_TIMEOUT + 1
        integration.reconcile_deployments(self.board)
        self.assertEqual(self.latest_batch()['state'], 'started')
        self.write_local_install_receipt('ok')
        self.board.sessions[child]['status_pending'] = False
        self.complete_deployment()
        self.assert_restarted_deploy_settled(source)
        self.report_followup.assert_not_called()
        self.assertEqual(len(self.launched), 1)

    def test_single_deploy_restart_resumes_remaining_release_and_reports(self):
        source = self.add_merge('install-complete-resume')
        self.dispatch()
        original = dict(self.board.sessions[source])
        self.write_local_install_receipt('ok')
        child = self.restart_deployment_board(status='completed', last_event='host_idle_verified')
        self.board.sessions[source] = original

        def launch_resume(board, sid, prompt, request_id, *, task_kind):
            if task_kind == 'deploy_restart_resume':
                board.sessions[sid].update(status='running')
                board.followups[sid] = {'status': 'running', 'client_request_id': request_id, 'submitted_at': time.time()}
            else:
                handlers.finish_post_deploy_report(board, sid, request_id, completed=True)

        self.report_followup.side_effect = launch_resume
        self.dispatch()
        batch = self.latest_batch()
        self.assertEqual((batch['state'], batch['restart_resume_count']), ('started', 1))
        self.assertEqual(self.store.get_repo_lease(str(self.repo))['holder_id'], batch['batch_id'])
        self.report_followup.assert_called_once()
        _, sid, prompt, request_id = self.report_followup.call_args.args
        self.assertEqual(sid, child)
        self.assertEqual(request_id, f'deploy_restart_{batch["batch_id"][:12]}_1')
        self.assertEqual(self.report_followup.call_args.kwargs, {'task_kind': 'deploy_restart_resume'})
        self.assertIn('2.0.3', prompt)
        self.assertIn('INSTALL_STATUS=OK', prompt)
        self.assertIn('严禁再次运行 install-app.sh 或重启本机 Tower.app', prompt)
        self.assertTrue(self.board.followups[child]['restart_resumed'])

        self.board.sessions[child].update(status='completed', last_event='turn_complete')
        self.board.followups[child]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': '剩余发布步骤已完成'}], 'revision': 1,
        }):
            self.dispatch()
        self.assert_restarted_deploy_settled(source)
        self.assertEqual(self.report_followup.call_count, 2)
        self.assertEqual(self.report_followup.call_args.args[1], source)
        self.assertEqual(self.report_followup.call_args.kwargs['task_kind'], 'post_deploy_report')
        self.assertEqual(self.callback(source)['state'], 'reported')

    def test_single_deploy_restart_retry_limit_persists_across_restarts(self):
        self.add_merge('install-resume-limit')
        self.dispatch()
        self.write_local_install_receipt('ok')
        for attempt in range(1, integration._MAX_DEPLOY_RESTART_RESUMES + 1):
            self.restart_deployment_board(status='failed', last_event='host_exited')
            integration.reconcile_deployments(self.board)
            self.assertEqual(self.report_followup.call_count, attempt)
            self.assertEqual(self.latest_batch()['restart_resume_count'], attempt)
            self.assertEqual(self.latest_batch()['state'], 'started')
        self.restart_deployment_board(status='failed', last_event='host_exited')
        integration.reconcile_deployments(self.board)
        self.assertEqual(self.report_followup.call_count, integration._MAX_DEPLOY_RESTART_RESUMES)
        self.assertEqual(self.latest_batch()['state'], 'blocked')
        self.assertEqual(self.latest_batch()['message'], integration._RESTART_INTERRUPTED_AFTER_INSTALL)
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_single_deploy_restart_preserves_manual_stop(self):
        self.add_merge('install-resume-manual-stop')
        self.dispatch()
        self.write_local_install_receipt('ok')
        self.restart_deployment_board(status='completed', last_event='board_stopped')
        self.dispatch()
        self.report_followup.assert_not_called()
        self.assertEqual(self.latest_batch()['state'], 'blocked')

    def test_interrupted_deploy_report_is_redelivered_twice_then_fails(self):
        source = self.add_merge('retry-interrupted-report')
        self.dispatch()
        self.complete_deployment()
        self.assertEqual(self.callback(source)['state'], 'dispatched')
        for attempt in (1, 2):
            task = dict(self.board.sessions[source], status='running')
            self.board = self.make_board()
            self.board.sessions[source] = task
            handlers.reconcile_worktree_dispatch(self.board, {})
            meta = self.store.get_worktree(source)['meta']
            pending = meta['pending_post_deploy_continuation']
            self.assertNotIn('claimed', pending)
            self.assertEqual(pending['restart_requeue_count'], attempt)
            self.assertEqual(self.callback(source)['state'], 'pending')
            self.board.sessions[source]['status'] = 'completed'
            integration.flush_pending_post_deploy_continuations(self.board)
            self.assertEqual(self.callback(source)['state'], 'dispatched')
            self.assertEqual(self.report_followup.call_count, attempt + 1)
        handlers.reconcile_worktree_dispatch(self.board, {})
        self.assertEqual(self.callback(source)['state'], 'failed')
        self.assertEqual(self.report_followup.call_count, 3)

    def test_interrupted_deploy_report_with_saved_reply_is_not_redelivered(self):
        source = self.add_merge('saved-report-reply')
        self.dispatch()
        self.complete_deployment()
        pending = self.store.get_worktree(source)['meta']['pending_post_deploy_continuation']
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={'messages': [
            {'role': 'user', 'text': integration._post_deploy_report_prompt(pending)},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '发布成功'},
        ]}):
            handlers.reconcile_worktree_dispatch(self.board, {})
        self.assertEqual(self.callback(source)['state'], 'reported')
        self.report_followup.assert_called_once()

    def test_worktree_conflict_waits_for_pending_cli_restart_resume(self):
        source = self.add_merge('recovering-cli-conflict', deploy=False)
        record = self.store.get_worktree(source)
        job = handlers._create_turn_integration(self.store, record)
        record = self.store.get_worktree(source)
        repair, _, _ = handlers._prepare_conflict_resolution(self.board, source, record, self.store, job)
        self.board = self.make_board()
        self.board.sessions[source] = {
            'session_id': source, 'status': 'completed', 'last_error': '宿主已退出', 'provider': 'codex',
        }
        pending = set()
        cli_recovery = SimpleNamespace(
            reconcile_interrupted_cli_turns=Mock(side_effect=lambda _: pending.add(source)),
            has_pending_cli_restart_resume=lambda _, sid: sid in pending,
        )
        with patch.dict(sys.modules, {'tatai.core.cli_restart_resume': cli_recovery}):
            handlers.reconcile_worktree_dispatch(self.board, {})
            cli_recovery.reconcile_interrupted_cli_turns.assert_called_once_with(self.board)
            self.assertEqual(handlers._classify_auto_merge_turn(self.board, source), ('running', None))
            self.assertEqual(handlers._deploy_turn_state(self.board, source), 'running')
        job = self.store.get_integration_job(repair['job_id'])
        self.assertEqual(job['state'], 'conflict_returning')
        self.assertTrue(job['meta']['repair_dispatched'])
        self.assertFalse(self.launched)

    def test_startup_reattaches_completed_local_install_then_settles(self):
        source = self.add_merge('install-already-completed')
        self.dispatch()
        completed_at = time.time()
        self.write_local_install_receipt('ok', completed_at=completed_at)
        child = self.restart_deployment_board()
        self.assertEqual(self.latest_batch()['state'], 'started')
        self.board.sessions[child].update(status='completed', last_event='host_exited')
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [
                {'role': 'user', 'text': '部署 Tower'},
                {'role': 'assistant', 'phase': 'final_answer', 'text': '部署与验收已完成',
                 'timestamp': completed_at + 3},
            ], 'revision': 1,
        }):
            self.dispatch()
        self.assert_restarted_deploy_settled(source)
        self.report_followup.assert_not_called()

    def test_restart_resumes_deployment_with_progress_before_install_finished(self):
        progress = {'role': 'assistant', 'phase': 'final_answer', 'text': '开始覆盖安装 Tower'}
        cases = (
            ('claude', 'tool-only', [progress, {'role': 'assistant', 'tool_only': True}]),
            ('antigravity', 'commentary', [progress, {'role': 'assistant', 'phase': 'commentary', 'text': '安装中'}]),
            ('codex', 'tool-steps', [{**progress, 'tool_steps': [{'name': 'shell'}]}]),
            ('codex', 'no-task-complete', [{**progress, 'phase': None}]),
            ('antigravity', 'old-timestamp', [progress]),
        )
        for provider, case, tail in cases:
            with self.subTest(provider=provider, case=case):
                self.board = self.make_board()
                self.report_followup.reset_mock(side_effect=True)
                launch_count = len(self.launched)
                self.add_merge(case, host=provider)
                self.dispatch()
                self.assertEqual(len(self.launched), launch_count + 1, self.latest_batch()['message'])
                completed_at = time.time()
                self.write_local_install_receipt('ok', completed_at=completed_at)
                if case == 'old-timestamp':
                    tail = [{**progress, 'timestamp': datetime.fromtimestamp(
                        completed_at - 5, timezone.utc,
                    ).isoformat().replace('+00:00', 'Z')}]
                interrupted = {'last_event': 'host_idle_verified'}
                if provider == 'claude':
                    interrupted.update(last_event='orphaned_cli_turn', last_error=claude_turns.ORPHANED_TURN_ERROR)
                child = self.restart_deployment_board(
                    status='completed', provider=provider, completed_at=completed_at, **interrupted,
                )
                self.board.update_followup = Mock()
                self.report_followup.reset_mock()

                def launch_resume(board, sid, prompt, request_id, *, task_kind):
                    if provider == 'claude':
                        return self.dispatch_internal(board, sid, prompt, request_id, task_kind=task_kind)
                    board.sessions[sid]['status'] = 'running'
                    board.followups[sid] = {'status': 'running', 'client_request_id': request_id}

                self.report_followup.side_effect = launch_resume
                with patch.object(transcripts, 'read_transcript', return_value={
                    'messages': [{'role': 'user', 'text': '部署 Tower'}, *tail],
                }), patch.object(claude_turns.cli_turn_runner, 'CliTurnRunner') as runner:
                    self.dispatch()
                    if provider == 'claude':
                        runner.return_value.start.assert_called_once()
                        self.assertNotIn('last_error', self.board.sessions[child])
                        self.assertNotIn('last_event', self.board.sessions[child])
                        self.assertNotIn('completed_at', self.board.sessions[child])
                        self.assertEqual(handlers._deploy_turn_state(self.board, child), 'running')
                batch = self.latest_batch()
                self.assertEqual((batch['state'], batch['restart_resume_count']), ('started', 1), batch['message'])
                self.report_followup.assert_called_once()
                self.assertEqual(self.report_followup.call_args.args[1], child)
                self.assertEqual(self.report_followup.call_args.kwargs['task_kind'], 'deploy_restart_resume')
                self.assertIn('INSTALL_STATUS=OK', self.report_followup.call_args.args[2])
                self.assertNotEqual(self.row()['last_deployed_commit'], batch['target_commit'])
                integration._finish(self.board, str(self.repo), batch['batch_id'], error='测试结束')
                integration.dismiss_blocker(self.board, self.row()['session_id'], {'batch_id': batch['batch_id']})

    def test_startup_reattaches_child_already_completed(self):
        source = self.add_merge('child-already-completed')
        self.dispatch()
        self.restart_deployment_board(status='completed')
        self.assertEqual(self.latest_batch()['state'], 'started')
        self.complete_deployment()
        self.assert_restarted_deploy_settled(source)

    def test_startup_preserves_active_team_restart_checkpoint_and_settles_resumed_turn(self):
        config = {'id': 'restart-deploy', 'roles': [{'id': 'lead', 'host': 'codex'}]}
        source = self.add_merge('team-restart', host='team')
        teams.enable_team_session(source, config)
        teams.update_team_state(source, status='completed')
        submitted = time.time() - 10

        def launch_team(launch, handler):
            status, body = self.launch_batch(launch, handler)
            sid = body['threadId']
            self.board.sessions[sid]['is_team_root'] = True
            self.board.followups[sid] = {'status': 'running', 'submitted_at': submitted}
            teams.enable_team_session(sid, launch.payload['team'])
            return status, body

        self.launch.side_effect = launch_team
        self.dispatch()
        self.assertEqual(self.latest_batch()['host'], 'team')
        self.assertEqual(self.latest_batch()['deploy_submitted_at'], submitted)
        self.write_local_install_receipt('ok')
        child = self.launched[-1][0]
        checkpoint = {'kind': 'service_restart', 'checkpoint_id': 'restart-deploy-checkpoint',
                      'auto_resume_until': time.time() + 60, 'dynamic_resume_role_id': 'lead'}
        teams.update_team_state(child, status='paused_checkpoint', checkpoint=checkpoint)
        with patch.object(integration, '_settle_lost_team_turn', wraps=integration._settle_lost_team_turn) as settle_lost:
            self.restart_deployment_board(status='completed')
            settle_lost.assert_not_called()
        self.assertEqual(self.latest_batch()['state'], 'started')
        self.assertEqual(teams.get_team_session(child)['state']['checkpoint'], checkpoint)
        self.assertEqual(handlers._deploy_turn_state(self.board, child), 'running')
        self.write_local_install_receipt('installing')
        with patch.object(team_orchestrator, 'start_team_turn') as start:
            team_orchestrator._poll_native_resume(self.board, {child: checkpoint}, set())
        start.assert_not_called()
        self.write_local_install_receipt('ok')

        for inactive in ({**checkpoint, 'auto_resume_until': time.time() - 1},
                         {**checkpoint, 'kind': 'harness_unavailable'}):
            teams.update_team_state(child, checkpoint=inactive)
            self.assertEqual(handlers._classify_auto_merge_turn(self.board, child), ('blocked', 'turn_paused'))
        teams.update_team_state(child, checkpoint=checkpoint)

        self.board.record_followup_request = Mock()
        with patch.object(team_orchestrator, '_run_dynamic_flow', return_value='completed') as resume, \
                patch.object(team_orchestrator, 'persist_observed'), \
                patch.object(team_orchestrator, '_dispatch_next_team_followup'), \
                patch.object(handlers, 'dispatch_ready_worktree_auto_merges'):
            team_orchestrator.start_team_turn(
                self.board, child, resume_checkpoint=True, record_user_entry=False,
                expected_checkpoint_id=checkpoint['checkpoint_id'], auto_resume_until=checkpoint['auto_resume_until'],
            )
            for worker in threading.enumerate():
                if worker.name == f'team-orch-{child[:8]}':
                    worker.join(5)
                    self.assertFalse(worker.is_alive())
        prompt = resume.call_args.args[4]
        self.assertIn('2.0.3', prompt)
        self.assertIn('INSTALL_STATUS=OK', prompt)
        self.assertIn('严禁再次运行 install-app.sh 或重启本机 Tower.app', prompt)
        self.assertTrue(self.board.followups[child]['restart_resumed'])
        self.assertGreater(self.board.followups[child]['submitted_at'], submitted)
        self.assertEqual(handlers._deploy_turn_state(self.board, child), 'completed')
        self.dispatch()
        self.assert_restarted_deploy_settled(source)

    def test_startup_reattaches_tower_repo_then_times_out_pending_child(self):
        for relative in ('macos/scripts/install-app.sh', 'tatai/core/worktree_integrator.py'):
            path = self.repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.commit(self.repo, 'Tower repo files')
        source = self.add_merge('tower-pending')
        self.dispatch()
        self.restart_deployment_board(status_pending=True)
        batch_id = self.latest_batch()['batch_id']
        integration.reconcile_deployments(self.board)
        self.assertEqual(self.latest_batch()['state'], 'started')
        integration._runtime(self.board)[batch_id]['reattached_at'] -= integration._RESTART_REATTACH_TIMEOUT + 1
        self.report_followup.side_effect = RuntimeError('宿主暂不可用')
        integration.reconcile_deployments(self.board)
        batch = self.latest_batch()
        self.assertEqual(batch['state'], 'blocked')
        self.assertTrue(batch['restart_lost'])
        self.assertEqual(batch['message'], '服务重启后部署失联，请核对后重试')
        self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'merged')
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))

    def test_restart_pending_timeout_reports_confirmed_local_install(self):
        self.add_merge('installed-child-pending')
        self.dispatch()
        self.write_local_install_receipt('ok')
        self.restart_deployment_board(status_pending=True)
        batch_id = self.latest_batch()['batch_id']
        integration._runtime(self.board)[batch_id]['reattached_at'] -= integration._RESTART_REATTACH_TIMEOUT + 1
        self.report_followup.side_effect = RuntimeError('宿主暂不可用')
        integration.reconcile_deployments(self.board)
        batch = self.latest_batch()
        self.assertEqual(batch['state'], 'blocked')
        self.assertFalse(batch['restart_lost'])
        self.assertEqual(batch['message'], '本机安装已完成并重启生效，但部署会话重启后未回报结束，请核对剩余发布步骤')
        self.assertIsNone(self.row()['last_deployed_commit'])

    def test_restart_blocked_child_reports_confirmed_local_install_and_original_error(self):
        self.add_merge('installed-child-failed')
        self.dispatch()
        self.write_local_install_receipt('ok')
        self.restart_deployment_board(status='failed', error_detail='发布步骤中断')
        self.report_followup.side_effect = RuntimeError('宿主暂不可用')
        integration.reconcile_deployments(self.board)
        batch = self.latest_batch()
        self.assertEqual(batch['state'], 'blocked')
        self.assertEqual(batch['message'], '本机安装已完成并重启生效，但部署会话在重启后中断，请核对是否还有剩余发布步骤')
        self.assertEqual(batch['error_detail'], '发布步骤中断')
        self.assertIsNone(self.row()['last_deployed_commit'])

    def test_startup_rejects_abnormal_host_completion_without_final_answer(self):
        self.report_followup.side_effect = RuntimeError('宿主暂不可用')
        for event, receipt in (('host_exited', 'ok'), ('orphaned_cli_turn', None), ('host_idle_timeout', 'stale')):
            with self.subTest(event=event, receipt=receipt):
                source = self.add_merge(event)
                self.dispatch()
                if receipt == 'ok':
                    self.write_local_install_receipt('ok')
                elif receipt == 'stale':
                    old = self.latest_batch()['started_at'] - 10
                    self.write_local_install_receipt('ok', started_at=old, completed_at=old)
                else:
                    (self.data / integration._LOCAL_INSTALL_RECEIPT_FILE).unlink(missing_ok=True)
                self.restart_deployment_board(status='completed', last_event=event)
                self.assertEqual(self.latest_batch()['state'], 'started')
                with patch.object(transcripts, 'read_raw_host_transcript', return_value={
                    'messages': [{'role': 'assistant', 'phase': 'commentary', 'text': '正在发布'}], 'revision': 1,
                }):
                    self.dispatch()
                batch = self.latest_batch()
                self.assertEqual(batch['state'], 'blocked')
                expected = ('本机安装已完成并重启生效，但部署会话在重启后中断，请核对是否还有剩余发布步骤'
                            if receipt == 'ok' else '服务重启后部署失联，请核对后重试')
                self.assertEqual(batch['message'], expected)
                self.assertIsNone(self.row()['last_deployed_commit'])
                self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'merged')
                integration.dismiss_blocker(self.board, self.row()['session_id'], {'batch_id': batch['batch_id']})

    def test_startup_reacquires_expired_deploy_lease_then_settles(self):
        source = self.add_merge('expired-deploy-lease')
        self.dispatch()
        batch = self.latest_batch()
        self.write_local_install_receipt('ok')
        with self.store._write() as conn:
            conn.execute('UPDATE worktree_repo_leases SET expires_at=? WHERE repo_root=?', (time.time() - 1, str(self.repo)))

        self.restart_deployment_board()
        lease = self.store.get_repo_lease(str(self.repo))
        self.assertEqual(lease['holder_id'], batch['batch_id'])
        self.assertGreater(lease['acquired_at'], batch['lease_acquired_at'])
        self.assertEqual(self.latest_batch()['lease_acquired_at'], lease['acquired_at'])
        self.complete_deployment()
        self.assert_restarted_deploy_settled(source)

    def test_startup_does_not_reacquire_deploy_lease_held_by_another_operation(self):
        source = self.add_merge('competing-deploy-lease')
        self.dispatch()
        batch = self.latest_batch()
        self.write_local_install_receipt('ok')
        root = str(self.repo)
        self.store.release_repo_lease(root, **integration._lease_keys(batch))
        competitor = self.store.acquire_repo_lease(root, holder_kind='merge', holder_id='competing-merge')

        self.restart_deployment_board()
        self.assertEqual(self.store.get_repo_lease(root), competitor)
        self.assertEqual(self.latest_batch()['state'], 'blocked')
        self.assertTrue(self.latest_batch()['restart_lost'])
        self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'merged')

    def test_startup_releases_a_lease_created_before_its_batch_was_persisted(self):
        row = integration.ensure_repo_integrator(self.store, self.repo)
        lease = self.store.acquire_repo_lease(
            str(self.repo), holder_kind='deploy', holder_id=str(uuid.uuid4()),
            owner_session_id=row['session_id'], lease_ttl=120,
        )
        self.assertIsNotNone(lease)
        handlers.reconcile_worktree_dispatch(self.board, {})
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        self.assertEqual(self.row()['meta']['batches'], [])
        self.launch.assert_not_called()

    def test_queued_legacy_receipt_is_batched_without_reprojecting_old_history(self):
        source = self.add_merge('legacy', deploy=False)
        self.dispatch()
        head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        prior = self.add_task(self.repo)
        at = time.time() - 10
        self.store.update_worktree_meta(source, {
            'deploy_session_ids': [{'session_id': prior, 'state': 'settled', 'started_at': at}],
            'deploy_handoff': {'state': 'queued', 'target_branch': 'main', 'merged_commit': head, 'at': at},
        })
        self.dispatch()
        self.assertEqual(len(self.launched), 1)
        batch = self.row()['meta']['batches'][0]
        self.assertEqual(batch['job_ids'], [])
        self.assertEqual(batch['source_sessions'][0]['session_id'], source)
        self.assertEqual(batch['source_sessions'][0]['change_summary'], '更新 legacy.txt')
        self.assertEqual(self.handoff(source)['integrator_session_id'], self.row()['session_id'])
        children = handlers.deploy_children_for_parent(self.board, source)
        self.assertEqual([entry['session_id'] for entry in children], [prior])
        self.assertEqual(handlers.deploy_parent_for_session(self.board, self.launched[0][0]), self.row()['session_id'])

    def test_records_only_the_latest_fifty_merge_events(self):
        sid = self.add_merge('many', deploy=False)
        record = self.store.get_worktree(sid)
        for index in range(54):
            integration.record_merge_event(
                self.board, record, {'target_branch': 'main', 'merged_commit': str(index)}, job_id=str(index),
            )
        current = self.row()['meta']['events']
        self.assertEqual([event['merged_commit'] for event in current], [str(index) for index in range(4, 54)])
        self.launch.assert_not_called()

    def test_change_summary_priority_and_legacy_fallback(self):
        changes = {'summary': '修复合回', 'summary_source': 'commit', 'commit_count': 2,
                   'file_count': 4, 'files_preview': ['src/first.py', 'src/second.py']}
        self.assertEqual(integration._resolve_change_summary(changes, deploy_summary='明确发布摘要'),
                         ('修复合回', 'commit'))
        for empty in ({'summary_source': 'empty'}, {'commit_count': 0, 'file_count': 0}):
            self.assertEqual(integration._resolve_change_summary(empty, deploy_summary='明确发布摘要'),
                             ('无新增代码改动', 'empty'))
        changes.update(summary='', summary_source='')
        self.assertEqual(integration._resolve_change_summary(changes, deploy_summary='更' * 200),
                         ('更' * 160, 'deploy_summary'))
        for generic in ('随本批主干一并发布', str(uuid.uuid4()), ' '):
            self.assertEqual(integration._resolve_change_summary(changes, deploy_summary=generic),
                             ('更新 first.py、second.py 等 4 个文件', 'files'))
        for files, expected in ((['src/only.py'], '更新 only.py'),
                                (['src/a.py', 'src/b.py'], '更新 a.py、b.py')):
            self.assertEqual(integration._resolve_change_summary({'files_preview': files}), (expected, 'files'))
        self.assertEqual(integration._resolve_change_summary({}), ('', ''))

    def test_transcript_reads_legacy_sqlite_rows_and_resolves_latest_titles(self):
        sid = self.add_task(self.repo, title='当前标题')
        record, _ = self.create(sid, title='工作区初始标题')
        self.board.sessions[sid]['custom_title'] = '保存时的自定义标题'
        integration.record_merge_event(
            self.board, record, {'target_branch': 'main', 'merged_commit': 'old-commit'}, manual=True,
        )
        row = self.row()
        self.assertEqual(row['meta']['events'][0]['source_title'], '保存时的自定义标题')
        self.assertNotIn('change_summary', row['meta']['events'][0])
        old_sources = [
            {'session_id': sid, 'title': '历史发布标题', 'merged_commit': 'old-commit'},
            {'session_id': sid, 'title': '另一笔发布标题', 'merged_commit': 'other-commit',
             'change_summary': '仅在发布来源中的摘要', 'commits': [{'subject': '仅在发布来源中的提交'}]},
            'legacy-string-source',
        ]
        batch = {
            'batch_id': 'old-batch', 'batch_seq': 1, 'batch_size': 3, 'state': 'settled',
            'target_branch': 'main', 'target_commit': 'old-commit', 'run_session_id': None,
            'launch_id': 'old-launch', 'job_ids': [], 'message': '已发布',
            'queued_at': time.time() - 2, 'started_at': None, 'completed_at': time.time() + 1,
            'post_deploy_commit': None, 'source_sessions': old_sources,
            'sources': [
                {**old_sources[0], 'implicit': True}, {**old_sources[1], 'implicit': False},
            ],
        }
        self.store.update_repo_integrator(str(self.repo), meta={**row['meta'], 'batches': [batch]})
        before = transcripts.read_transcript(self.board, row['session_id'])
        self.board.sessions[sid]['custom_title'] = '同长度的改名标题'
        after = transcripts.read_transcript(self.board, row['session_id'])
        event, deploy = after['messages']
        self.assertNotEqual(before['revision'], after['revision'])
        self.assertEqual(event['source_title'], '同长度的改名标题')
        self.assertEqual(deploy['source_sessions'], [
            {**old_sources[0], 'title': event['source_title'], 'implicit': True},
            {**old_sources[1], 'title': event['source_title'], 'implicit': False},
            old_sources[2],
        ])
        self.assertEqual(self.row()['meta']['batches'][0]['source_sessions'], old_sources)
        for query in (old_sources[2], '仅在发布来源中的摘要', '仅在发布来源中的提交'):
            result = session_search.search_sessions(self.board, query)
            self.assertEqual([match['session_id'] for match in result['matches']], [row['session_id']])
        del self.board.sessions[sid]
        event, deploy = transcripts.read_transcript(self.board, row['session_id'])['messages']
        self.assertEqual(event['source_title'], '保存时的自定义标题')
        self.assertEqual(deploy['source_sessions'][0]['title'], '历史发布标题')

    def test_single_host_deploy_prompt_declares_skip_context_archive_policy(self):
        from tatai.core import teams

        self.add_merge('single-host')
        self.dispatch()
        self.assertEqual(len(self.launched), 1)
        deploy_sid, prompt = self.launched[0]
        self.assertTrue(prompt.startswith('【Tower 主干部署】'))
        self.assertIn('默认主干分支代码在合并前已完成测试验证', prompt)
        self.assertIn('严禁再运行全量测试', prompt)
        policy = teams.extract_team_archive_policy(prompt)
        self.assertIsNotNone(policy)
        self.assertEqual(policy['archive_mode'], 'skip_context')
        self.assertIs(policy['user_input'], False)
        self.assertIs(policy['worktree_deploy'], True)
        self.assertEqual(policy['root_session_id'], self.row()['session_id'])

        # Transcript worker recovery must never misclassify a single-host deploy child as a team worker.
        transcript = Path(self.data) / 'deploy-child.jsonl'
        transcript.write_text(json.dumps({'content': prompt}, ensure_ascii=False) + '\n', encoding='utf-8')
        self.assertIsNone(teams.recover_worker_from_transcript_file(deploy_sid, 'antigravity', transcript))
        self.assertIsNone(teams.root_for_worker_session(deploy_sid))
        self.assertNotIn(deploy_sid, teams.all_hidden_worker_session_ids())

        # Legacy deploy transcripts without `worktree_deploy` (and without `role_id`) are also ignored.
        legacy_prompt = prompt.replace(',"worktree_deploy":true', '')
        legacy_transcript = Path(self.data) / 'legacy-deploy-child.jsonl'
        legacy_transcript.write_text(json.dumps({'content': legacy_prompt}, ensure_ascii=False) + '\n', encoding='utf-8')
        self.assertIsNone(teams.recover_worker_from_transcript_file(deploy_sid, 'antigravity', legacy_transcript))

        # Previously polluted team_worker_history rows (no role_id, non-team root) and stale task flags self-heal.
        teams.record_worker_history(self.row()['session_id'], deploy_sid, role_id=None, provider='antigravity')
        self.assertIsNone(teams.root_for_worker_session(deploy_sid))
        self.assertNotIn(deploy_sid, teams.all_hidden_worker_session_ids())
        self.board.sessions[deploy_sid]['is_team_worker'] = True
        integration.reconcile_deployments(self.board)
        self.assertNotIn('is_team_worker', self.board.sessions[deploy_sid])
        self.assertEqual(self.row()['status'], 'deploying')

    def test_team_deploy_batch_forces_skip_context_for_all_roles_without_mutating_source(self):
        from tatai.core import teams

        source_sid = str(uuid.uuid4())
        teams.enable_team_session(source_sid, teams.tiered_dev_preset())
        original = teams.get_team_session(source_sid, allow_migration=False)
        self.assertEqual(original['config']['roles'][0]['archive_mode'], 'auto')

        row = integration.ensure_repo_integrator(self.store, self.repo, host='team')
        head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        batch = {
            'batch_id': str(uuid.uuid4()),
            'batch_seq': 1,
            'target_branch': 'main',
            'target_commit': head,
            'sources': [{
                'session_id': source_sid,
                'branch_name': 'tower/source',
                'merged_commit': head,
                'title': '原编队会话',
                'original_task': '修复并发布',
                'host': 'team',
                'request': {'deploy_summary': '部署主干'},
            }],
        }
        request = integration._batch_request(row, batch, None)
        self.assertEqual(request['host'], 'team')
        self.assertNotIn('<tower-archive-policy>', request['prompt'])
        self.assertTrue(request['team']['roles'])
        self.assertIs(request['team']['final_gate']['enabled'], False)
        for role in request['team']['roles']:
            self.assertEqual(role['archive_mode'], 'skip_context')
            self.assertIs(role['review_gate'], False)
            self.assertEqual(
                teams.resolve_role_archive_mode(request['team'], role, is_coordinator=True, is_root_worker=True),
                'skip_context',
            )
        reloaded = teams.get_team_session(source_sid, allow_migration=False)
        self.assertEqual(reloaded['config']['roles'][0]['archive_mode'], 'auto')
        self.assertIs(reloaded['config']['final_gate']['enabled'], True)

        # Cached legacy team_config on the integrator row is also upgraded to skip_context without gates.
        row['meta']['team_config'] = original['config']
        manual_batch = {**batch, 'batch_seq': 2, 'sources': []}
        manual_request = integration._batch_request(row, manual_batch, {'prompt': '手动触发部署'})
        self.assertEqual(manual_request['host'], 'team')
        self.assertIs(manual_request['team']['final_gate']['enabled'], False)
        self.assertTrue(all(role['archive_mode'] == 'skip_context' and role['review_gate'] is False
                            for role in manual_request['team']['roles']))

    def test_manual_deploy_includes_undeployed_merges_and_skips_already_deployed_history(self):
        first = self.add_merge('first')
        self.dispatch()
        child1, _ = self.launched[0]
        head1 = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        self.board.sessions[child1]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': f'TOWER_DEPLOY_VERIFIED {head1}'}],
            'revision': 1,
        }):
            self.dispatch()
        self.assertEqual(self.row()['last_deployed_commit'], head1)

        # Simulate a legacy merged job whose commit is already covered by last_deployed_commit.
        legacy_sid = self.add_task(self.repo, title='历史已发改动')
        legacy_record, _ = self.create(legacy_sid)
        legacy_job = self.store.create_integration_job(
            str(uuid.uuid4()), repo_root=str(self.repo), worktree_session_id=legacy_sid,
            bound_session_id=legacy_sid, turn_key='legacy-turn', branch_name=legacy_record['branch_name'],
            target_branch='main', state='merged', deploy_requested=False,
        )
        self.store.update_integration_job(legacy_job['job_id'], merged_commit=head1)

        # Keep integrator host as antigravity while subsequent undeployed merges come from codex worktrees.
        self.store.update_repo_integrator(str(self.repo), host='antigravity')
        m1 = self.add_merge('auto-one', deploy=False)
        m2 = self.add_merge('auto-two', deploy=False)
        m3 = self.add_merge('auto-three', deploy=False)
        for _ in range(3):
            self.dispatch()
        self.assertEqual([self.store.get_latest_integration_job(sid)['state'] for sid in (m1, m2, m3)],
                         ['merged', 'merged', 'merged'])
        self.assertEqual(len(self.launched), 1)
        view = integration.integrator_session_views(self.board, session_id=self.row()['session_id'])[0]
        self.assertEqual(view['integrator']['pending_deploy_count'], 0)

        integration.request_deployment(self.board, self.row()['session_id'], {'retry': False})
        self.dispatch()
        self.assertEqual(len(self.launched), 2)
        child2, prompt2 = self.launched[1]
        batch2 = self.row()['meta']['batches'][1]
        expected_ids = [self.store.get_latest_integration_job(sid)['job_id'] for sid in (m1, m2, m3)]
        self.assertEqual(batch2['batch_size'], 3)
        self.assertEqual(batch2['job_ids'], expected_ids)
        self.assertNotIn(legacy_job['job_id'], batch2['job_ids'])
        self.assertEqual([item['session_id'] for item in batch2['source_sessions']], [m1, m2, m3])
        self.assertEqual(batch2['host'], 'antigravity')
        self.assertIn('auto-one', prompt2)
        self.assertIn('auto-three', prompt2)
        self.assertNotIn('请核对原任务的部署授权', prompt2)

        head2 = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        self.board.sessions[child2]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': f'TOWER_DEPLOY_VERIFIED {head2}'}],
            'revision': 1,
        }):
            self.dispatch()
        for sid in (m1, m2, m3):
            self.assertEqual(self.store.get_latest_integration_job(sid)['state'], 'deployed')
            self.assertEqual(self.handoff(sid)['state'], 'settled')

        # A subsequent manual deploy with no new commits does not re-include already deployed merges.
        integration.request_deployment(self.board, self.row()['session_id'], {'retry': False})
        self.dispatch()
        batch3 = self.row()['meta']['batches'][2]
        self.assertEqual(batch3['batch_size'], 0)
        self.assertEqual(batch3['job_ids'], [])

    def test_explicit_deploy_batches_prior_undeployed_merges_and_keeps_explicit_host(self):
        passive = self.add_merge('passive-fix', deploy=False)
        self.dispatch()
        self.assertFalse(self.launched)

        explicit = self.add_task(self.repo, title='explicit-release')
        record, checkout = self.create(explicit, host='antigravity')
        self.board.sessions[explicit]['cwd'] = str(checkout)
        self.board.sessions[explicit]['provider'] = 'antigravity'
        self.board.sessions[explicit]['custom_title'] = '最新发布标题'
        (checkout / 'explicit.txt').write_text('explicit')
        older = self.commit(checkout, '提交明细可以检索')
        (checkout / 'explicit.txt').write_text('updated')
        head = self.commit(checkout, '完善发布来源摘要')
        handlers.arm_worktree_auto_merge(self.board, explicit, prompt='修复问题并部署到生产环境')
        self.dispatch()

        self.assertEqual(len(self.launched), 1)
        batch = self.row()['meta']['batches'][0]
        self.assertEqual(batch['batch_size'], 2)
        self.assertEqual([item['session_id'] for item in batch['source_sessions']], [explicit, passive])
        self.assertEqual(batch['host'], 'antigravity')
        active, implicit = batch['source_sessions']
        self.assertEqual((active['title'], active['implicit']), ('最新发布标题', False))
        self.assertEqual((implicit['change_summary'], implicit['change_summary_source'], implicit['implicit']),
                         ('更新 passive-fix.txt', 'files', True))
        self.assertEqual((active['commit_count'], active['file_count'], active['files_preview']),
                         (2, 1, ['explicit.txt']))
        self.assertEqual(active['commits'], [
            {'hash': head[:8], 'subject': '完善发布来源摘要'}, {'hash': older[:8], 'subject': '提交明细可以检索'},
        ])
        job = self.store.get_latest_integration_job(explicit)
        self.assertEqual(job['meta']['merge_changes']['summary'], active['change_summary'])
        event = self.row()['meta']['events'][-1]
        self.assertEqual(event['source_title'], active['title'])
        for key in ('change_summary', 'change_summary_source', 'commit_count', 'file_count', 'commits', 'files_preview'):
            self.assertEqual(event[key], active[key])
        child, prompt = self.launched[0]
        self.assertIn('改动摘要：完善发布来源摘要', prompt)
        self.assertIn('改动摘要：更新 passive-fix.txt', prompt)
        for query in ('完善发布来源摘要', '提交明细可以检索', '更新 passive-fix.txt'):
            with self.subTest(query=query):
                results = session_search.search_sessions(self.board, query)
                self.assertEqual([m['session_id'] for m in results['matches']], [self.row()['session_id']])
        self.board.sessions[child]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': '部署已完成'}],
            'revision': 1,
        }):
            self.dispatch()
        self.assertEqual(self.store.get_latest_integration_job(explicit)['state'], 'deployed')
        self.assertEqual(self.store.get_latest_integration_job(passive)['state'], 'deployed')
        self.report_followup.assert_called_once()
        self.assertEqual(self.report_followup.call_args.args[1], explicit)
        self.assertIsNone(self.store.get_worktree(passive)['meta'].get('pending_post_deploy_continuation'))

    def test_manual_deploy_after_blocked_batch_still_includes_unsettled_merges(self):
        first = self.add_merge('before-restart', deploy=False)
        self.dispatch()
        self.assertFalse(self.launched)

        integration.request_deployment(self.board, self.row()['session_id'], {'retry': False})
        self.dispatch()
        batch1 = self.row()['meta']['batches'][0]
        self.assertEqual(batch1['batch_size'], 1)
        self.assertEqual([item['session_id'] for item in batch1['source_sessions']], [first])

        # Simulate restart loss so batch 1 becomes blocked without advancing last_deployed_commit.
        self.board = self.make_board()
        handlers.reconcile_worktree_dispatch(self.board, {})
        self.assertEqual(self.row()['status'], 'blocked')

        second = self.add_merge('after-restart', deploy=False)
        self.dispatch()
        integration.request_deployment(self.board, self.row()['session_id'], {'retry': False})
        self.dispatch()
        batch2 = self.row()['meta']['batches'][1]
        self.assertEqual(batch2['batch_size'], 2)
        self.assertEqual([item['session_id'] for item in batch2['source_sessions']], [first, second])

    def test_manual_deploy_without_retry_excludes_blocked_explicit_source(self):
        explicit = self.add_task(self.repo, title='blocked-explicit-release')
        _, checkout = self.create(explicit, host='antigravity')
        self.board.sessions[explicit].update(cwd=str(checkout), provider='antigravity')
        (checkout / 'explicit.txt').write_text('explicit')
        old_requirement = '部署到生产环境并执行旧批次专属验收'
        handlers.arm_worktree_auto_merge(self.board, explicit, prompt=old_requirement)
        self.dispatch()
        batch1 = self.row()['meta']['batches'][0]
        self.assertEqual(batch1['host'], 'antigravity')
        self.assertIn(old_requirement, self.launched[0][1])

        self.board = self.make_board()
        handlers.reconcile_worktree_dispatch(self.board, {})
        self.assertEqual(self.row()['meta']['batches'][0]['state'], 'blocked')
        self.assertEqual(self.store.get_latest_integration_job(explicit)['meta']['state'], 'blocked')
        self.store.update_repo_integrator(str(self.repo), host='codex')

        passive = self.add_merge('passive-after-block', deploy=False)
        self.dispatch()
        self.assertEqual(len(self.launched), 1)
        integration.request_deployment(self.board, self.row()['session_id'], {'retry': False})
        self.dispatch()
        batch2 = self.row()['meta']['batches'][1]
        self.assertEqual(batch2['batch_size'], 1)
        self.assertEqual([item['session_id'] for item in batch2['source_sessions']], [passive])
        self.assertEqual(batch2['host'], 'codex')
        self.assertEqual(self.store.get_latest_integration_job(explicit)['meta']['state'], 'blocked')
        self.assertNotIn(old_requirement, self.launched[1][1])
        self.assertNotIn(explicit, self.launched[1][1])

    def test_auto_deploy_setting_defaults_and_persists_per_worktree(self):
        self.assertIs(self.store.get_settings()['auto_deploy_after_merge'], True)
        self.assertIs(self.store.set_settings({'auto_deploy_after_merge': False})['auto_deploy_after_merge'], False)
        default, _ = self.create('default')
        disabled, _ = self.create('disabled', auto_deploy_after_merge=False)
        self.assertIs(self.store.get_worktree(default['session_id'])['meta']['auto_deploy_after_merge'], True)
        self.assertIs(self.store.get_worktree(disabled['session_id'])['meta']['auto_deploy_after_merge'], False)
        self.assertIs(self.store.get_settings()['auto_deploy_after_merge'], False)

    def test_setting_authorizes_explicit_batch_sources_and_keeps_their_callback(self):
        sid = self.add_merge('setting-authorized')
        record = self.store.get_worktree(sid)
        deferred = dict(record['meta']['deferred_deploy'], source='auto_deploy_setting')
        record = self.store.update_worktree_meta(sid, {'deferred_deploy': deferred})
        # A persisted job from an earlier release retains its deployment authorization.
        handlers._create_turn_integration(self.store, record)
        self.assertEqual(integration.resolve_deploy_callback(record)['state'], 'armed')
        self.dispatch()
        batch = self.latest_batch()
        source, = batch['sources']
        self.assertFalse(integration._is_implicit_source(source))
        self.assertEqual(source['request']['source'], 'auto_deploy_setting')
        self.assertEqual(self.callback(sid)['batch_id'], batch['batch_id'])

        for intent, authorized in (
            ({'source': 'auto_deploy_setting'}, True),
            ({'source': 'agent_handoff', 'authorized_by_setting': True}, True),
            ({'source': 'guard_blocked', 'authorized_by_setting': True}, True),
            ({'source': 'agent_handoff'}, False),
            ({'source': 'guard_blocked', 'authorized_by_setting': False}, False),
        ):
            with self.subTest(intent=intent):
                origin = integration._source(self.board, record, handoff={'request': intent})
                self.assertFalse(integration._is_implicit_source(origin))
                prompt = integration._batch_request(self.row(), dict(batch, sources=[origin]), None)['prompt']
                self.assertEqual('默认授权执行主干部署与基础健康核验' in prompt, authorized)
                self.assertEqual('请核对原任务的部署授权；缺少授权时停止并回报。' in prompt, not authorized)

    def test_batch_prompt_budgets_implicit_merges_after_explicit_authorization(self):
        row = integration.ensure_repo_integrator(self.store, self.repo)
        commit = 'a' * 40
        authority_notice = '请核对原任务的部署授权；缺少授权时停止并回报。'
        for branch_length in (45, 55, 160):
            with self.subTest(branch_length=branch_length):
                sources = [{
                    'session_id': str(uuid.uuid4()), 'branch_name': 'tower/' + 'b' * branch_length,
                    'merged_commit': commit, 'title': '来源标题' * 80, 'host': 'codex',
                    'request': {'source': 'agent_handoff'},
                } for _ in range(80)]
                sources += [{
                    **source, 'session_id': str(uuid.uuid4()), 'implicit': True,
                } for source in sources[:10]]
                batch = {
                    'batch_seq': 1, 'target_branch': 'main', 'target_commit': commit,
                    'sources': sources, 'source_sessions': [source['session_id'] for source in sources],
                    'batch_size': 90,
                }
                manual = {'prompt': '核对后发布' * 200}
                prompt = integration._batch_request(row, batch, manual)['prompt']
                self.assertLessEqual(len(prompt), MAX_PROMPT_CHARS)
                self.assertEqual(prompt.count(authority_notice), 80)
                for source in sources[:80]:
                    self.assertIn(f'原会话：{source["session_id"]}\n', prompt)
                self.assertIn(manual['prompt'], prompt)
                self.assertIn('<tower-archive-policy>', prompt)
                self.assertEqual((len(batch['sources']), len(batch['source_sessions']), batch['batch_size']),
                                 (90, 90, 90))

        # Give the boundary check short, untruncated explicit sources and derive
        # the prompt cap from the baseline so the footer and checkout path can vary.
        explicit = [dict(source, title='发布') for source in sources[:3]]
        explicit_batch = {**batch, 'sources': explicit}
        boundary_batch = {**batch, 'sources': [*explicit, *sources[-10:]]}
        manual = {'prompt': '核对后发布'}
        baseline = integration._batch_request(row, explicit_batch, manual)['prompt']
        summary_line = f'另有 10 笔未部署合回已包含在目标提交 {commit} 中'
        limit = len(baseline) + len(summary_line) + 2
        with patch('tatai.web.limits.MAX_PROMPT_CHARS', limit):
            prompt = integration._batch_request(row, boundary_batch, manual)['prompt']
            self.assertEqual(len(prompt), limit)
            self.assertEqual(prompt.replace(f'\n\n{summary_line}', ''), baseline)
        with patch('tatai.web.limits.MAX_PROMPT_CHARS', limit - 1):
            self.assertEqual(integration._batch_request(row, boundary_batch, manual)['prompt'], baseline)

    def test_undeployed_merge_collection_skips_other_branch_and_missing_commits(self):
        valid = self.add_merge('valid-merge', deploy=False)
        self.dispatch()
        head = self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()

        other_sid = self.add_task(self.repo, title='other-branch')
        other_record, _ = self.create(other_sid)
        other_job = self.store.create_integration_job(
            str(uuid.uuid4()), repo_root=str(self.repo), worktree_session_id=other_sid,
            bound_session_id=other_sid, turn_key='other-turn', branch_name=other_record['branch_name'],
            target_branch='release', state='merged', deploy_requested=False,
        )
        self.store.update_integration_job(other_job['job_id'], merged_commit=head)
        missing_sid = self.add_task(self.repo, title='missing-commit')
        missing_record, _ = self.create(missing_sid)
        missing_job = self.store.create_integration_job(
            str(uuid.uuid4()), repo_root=str(self.repo), worktree_session_id=missing_sid,
            bound_session_id=missing_sid, turn_key='missing-turn', branch_name=missing_record['branch_name'],
            target_branch='main', state='merged', deploy_requested=False,
        )
        self.store.update_integration_job(missing_job['job_id'], merged_commit='deadbeef' * 5)

        integration.request_deployment(self.board, self.row()['session_id'], {'retry': False})
        self.dispatch()
        batch = self.row()['meta']['batches'][0]
        self.assertEqual(batch['batch_size'], 1)
        self.assertEqual([item['session_id'] for item in batch['source_sessions']], [valid])

    def test_integrator_bridges_active_run_questions_and_keeps_waiting_batch_running(self):
        import antigravity_followups as antigravity_queue
        from tatai.hosts.antigravity.state import antigravity_waits
        from tatai.web import handler as web_handler

        self.store.update_repo_integrator(str(self.repo), host='antigravity')
        self.add_merge('ask-during-deploy')
        self.dispatch()
        deploy_sid, _ = self.launched[-1]
        integrator_sid = self.row()['session_id']
        self.board.sessions[deploy_sid].update(provider='antigravity', status='running')

        waits = antigravity_waits(self.board)
        ticket = waits.open(
            deploy_sid,
            'question',
            antigravity_queue.HEADLESS_DECISION_TIMEOUT,
            {
                'questions': [{
                    'question': '请选择安装方式',
                    'options': [{'label': '等待空闲安装', 'description': '不中断协同会话'}],
                    'multiSelect': False,
                }],
            },
        )
        # Active question wait must keep the deployment batch running instead of blocking it.
        self.board.sessions[deploy_sid]['desktop_awaiting_question'] = True
        self.assertEqual(handlers._deploy_turn_state(self.board, deploy_sid), 'running')
        integration.reconcile_deployments(self.board)
        self.assertEqual(self.latest_batch()['state'], 'started')

        handler = object.__new__(web_handler.Handler)
        self.board.booted_at = time.time()
        handler.server = self.board
        handler.current_principal = Mock(return_value=SimpleNamespace(kind='browser', authenticated=True, is_local=True))
        handler.from_local_browser = Mock(return_value=False)
        handler.send_json = Mock()
        handler.handle_question_answer = Mock()
        match = Mock()
        match.group.return_value = integrator_sid

        with patch.object(routes, '_installed_hosts_map', return_value={}):
            routes.get_sessions(handler, '/api/sessions', None)
        status, payload = handler.send_json.call_args.args
        self.assertEqual(status, 200)
        row, = [item for item in payload['sessions'] if item['session_id'] == integrator_sid]
        self.assertEqual(row['awaiting'], 'question')
        self.assertTrue(row['needs_input'])
        self.assertEqual(row['awaiting_ticket'], ticket['id'])
        self.assertEqual(row['pending_questions'][0]['id'], ticket['id'])

        routes.get_questions(handler, '', match)
        q_status, q_data = handler.send_json.call_args.args
        self.assertEqual(q_status, 200)
        self.assertEqual(q_data['pending'], row['pending_questions'])

        routes.post_questions(handler, '', match)
        handler.handle_question_answer.assert_called_with(deploy_sid)

        # Once the active batch settles and there is no active run, questions return empty rather than 404.
        waits.close(ticket['id'])
        self.board.sessions[deploy_sid].pop('desktop_awaiting_question', None)
        self.complete_deployment()
        routes.get_questions(handler, '', match)
        idle_status, idle_data = handler.send_json.call_args.args
        self.assertEqual(idle_status, 200)
        self.assertEqual(idle_data, {'connected': True, 'pending': []})

        handler.handle_question_answer.reset_mock()
        routes.post_questions(handler, '', match)
        post_status, _ = handler.send_json.call_args.args
        self.assertEqual(post_status, 409)
        handler.handle_question_answer.assert_not_called()

    def integrator_pending_handler(self):
        from tatai.web.handler import Handler

        self.add_merge('integrator-pending')
        self.dispatch()
        run_sid, _ = self.launched[-1]
        sid = self.row()['session_id']
        self.board.booted_at = time.time()
        self.board.read_markers.update(dict.fromkeys([sid, *self.board.sessions], time.time() + 10))
        handler = object.__new__(Handler)
        handler.server = self.board
        handler.current_principal = Mock(return_value=SimpleNamespace(
            kind='browser', authenticated=True, is_local=True, device_id=None,
        ))
        handler.from_local_browser = Mock(return_value=False)
        handler.send_json = Mock()
        return handler, sid, run_sid

    def integrator_pending_row(self, handler, sid):
        with patch.object(routes, '_installed_hosts_map', return_value={}):
            routes.get_sessions(handler, '/api/sessions', None)
        code, data = handler.send_json.call_args.args
        self.assertEqual(code, 200)
        return next(row for row in data['sessions'] if row['session_id'] == sid)

    def assert_integrator_pending_counts(self, baseline, pending):
        counts = summary.build_summary(self.board)
        for key in ('pending_count', 'needs_action_count', 'attention_count'):
            self.assertEqual(counts[key], baseline[key] + int(pending), key)
        for key in ('total_count', 'running_count', 'unread_count'):
            self.assertEqual(counts[key], baseline[key], key)

    def test_integrator_pending_approvals_project_and_route_to_active_run(self):
        from tatai.core.approvals.store import ApprovalStore

        handler, sid, run_sid = self.integrator_pending_handler()
        approvals = self.board.approvals = ApprovalStore(None)
        baseline = summary.build_summary(self.board)
        ticket = approvals.open(session_id=run_sid, endpoint='codex_app', channel='cli',
                                kind='tool', options=['allow_once'], on_decide=Mock())
        row = self.integrator_pending_row(handler, sid)
        self.assertEqual((row['pending_approvals'], row['needs_approval']), (1, True))
        self.assert_integrator_pending_counts(baseline, True)

        handler.path = f'/api/approvals?state=pending&session_id={sid}'
        routes.get_approvals(handler, handler.path, None)
        code, data = handler.send_json.call_args.args
        self.assertEqual(code, 200)
        projected, = data['approvals']
        self.assertEqual((projected['id'], projected['session_id'], projected['worker_session_id']),
                         (ticket['id'], sid, run_sid))
        self.assertTrue(projected['actions'])
        handler.read_browser_json = Mock(return_value={'decision': 'allow_once'})
        routes.post_approval_decide(handler, '', Mock(**{'group.return_value': ticket['id']}))
        self.assertEqual(handler.send_json.call_args.args[0], 200)
        self.assertFalse(self.integrator_pending_row(handler, sid)['needs_approval'])
        self.assert_integrator_pending_counts(baseline, False)

        worker_sid = self.add_task(self.repo, status='running')
        teams.enable_team_session(run_sid, {'id': 'release-team', 'roles': [{'id': 'lead', 'host': 'codex'}]})
        teams.bind_worker_session(run_sid, 'lead', worker_sid, 'codex', worker_sid)
        teams.update_team_state(run_sid, active_worker_sid=worker_sid, status='running')
        worker_ticket = approvals.open(session_id=worker_sid, endpoint='codex_app', channel='cli',
                                       kind='tool', options=['allow_once'], on_decide=Mock())
        self.assertEqual(self.integrator_pending_row(handler, sid)['pending_approvals'], 1)
        self.assert_integrator_pending_counts(baseline, True)
        routes.get_approvals(handler, handler.path, None)
        projected, = handler.send_json.call_args.args[1]['approvals']
        self.assertEqual((projected['session_id'], projected['worker_session_id']), (sid, worker_sid))
        routes.post_approval_decide(handler, '', Mock(**{'group.return_value': worker_ticket['id']}))
        self.assertEqual(handler.send_json.call_args.args[0], 200)

        bridge = Mock()
        self.board.followups[worker_sid] = {'status': 'needs_approval', 'bridge': bridge, 'approval': {'title': '安装'}}
        self.assertTrue(self.integrator_pending_row(handler, sid)['needs_approval'])
        self.assert_integrator_pending_counts(baseline, True)
        match = Mock(**{'group.return_value': sid})
        routes.get_followup(handler, '', match)
        code, response = handler.send_json.call_args.args
        self.assertEqual(code, 200)
        self.assertEqual(response['followup']['approval'], {'title': '安装'})
        self.assertEqual(response['outbox'], [])
        handler.path = f'/api/sessions/{sid}/messages'
        routes.get_messages(handler, handler.path, match)
        code, response = handler.send_json.call_args.args
        self.assertEqual(code, 200)
        self.assertEqual(response['followup']['status'], 'needs_approval')
        self.assertEqual(response['followup']['approval'], {'title': '安装'})
        self.assertEqual(response['queued_messages'], [])
        with patch.object(handler, 'current_principal', return_value=SimpleNamespace(kind='share_guest')):
            routes.get_messages(handler, handler.path, match)
            self.assertEqual(handler.send_json.call_args.args[0], 200)
            self.assertIsNone(handler.send_json.call_args.args[1]['followup'])
        handler.read_browser_json.return_value = {'decision': 'accept'}
        routes.post_approval(handler, '', match)
        bridge.approval_reply.put_nowait.assert_called_once_with('accept')
        self.assertEqual(handler.send_json.call_args.args[0], 200)
        self.board.followups.pop(worker_sid)
        self.assert_integrator_pending_counts(baseline, False)
        integration._finish(self.board, str(self.repo), self.latest_batch()['batch_id'])
        routes.get_messages(handler, handler.path, match)
        self.assertEqual(handler.send_json.call_args.args[0], 200)
        self.assertIsNone(handler.send_json.call_args.args[1]['followup'])
        routes.get_followup(handler, '', match)
        self.assertEqual(handler.send_json.call_args.args, (200, {
            'followup': None, 'queued_messages': [], 'outbox': [],
        }))
        routes.post_approval(handler, '', match)
        self.assertEqual(handler.send_json.call_args.args[0], 409)

    def test_integrator_pending_question_signals_and_launch_fallback(self):
        from tatai.hosts.antigravity.state import antigravity_waits
        from tatai.hosts.claude.state import claude_waits

        handler, sid, run_sid = self.integrator_pending_handler()
        task = self.board.sessions[run_sid]
        baseline = summary.build_summary(self.board)
        for provider, waits_for in (('antigravity', antigravity_waits), ('claude', claude_waits), ('codex', None)):
            with self.subTest(provider=provider):
                task['provider'] = provider
                stamp = events.board_signature(self.board)
                if waits_for:
                    waits = waits_for(self.board)
                    ticket = waits.open(run_sid, 'question', 60, {
                        'questions': [{'question': '确认继续？', 'options': [{'label': '继续'}]}],
                    })
                else:
                    task['desktop_awaiting_question'] = True
                row = self.integrator_pending_row(handler, sid)
                self.assertEqual(row['awaiting'], 'question')
                self.assertTrue(row['needs_input'])
                self.assertNotEqual(events.board_signature(self.board), stamp)
                self.assert_integrator_pending_counts(baseline, True)
                if waits_for:
                    waits.close(ticket['id'])
                else:
                    task.pop('desktop_awaiting_question')
                self.assertFalse(self.integrator_pending_row(handler, sid).get('needs_input'))
                self.assert_integrator_pending_counts(baseline, False)

        task['awaiting_question'] = True
        row = self.integrator_pending_row(handler, sid)
        self.assertEqual(row['awaiting'], 'question')
        self.assertTrue(row['needs_input'])
        task.pop('awaiting_question')

        bridge = Mock()
        bridge.pending_questions.return_value = [{'id': 'codex-question'}]
        self.board.followups[run_sid] = {'bridge': bridge, 'status': 'running', 'awaiting_question': False}
        stamp = events.board_signature(self.board)
        self.board.followups[run_sid]['awaiting_question'] = True
        self.assertNotEqual(events.board_signature(self.board), stamp)
        with patch('tatai.web.handlers.codex.AppServerBridge', Mock()):
            row = self.integrator_pending_row(handler, sid)
            self.assertEqual(row['awaiting_ticket'], 'codex-question')
            self.assert_integrator_pending_counts(baseline, True)
            bridge.pending_questions.return_value = []
            self.assertFalse(self.integrator_pending_row(handler, sid).get('needs_input'))
            self.assert_integrator_pending_counts(baseline, False)

        batch = {'batch_id': 'active', 'launch_id': 'launch-before-bind'}
        db_row = {'active_batch_id': 'active', 'meta': {'batches': [batch]}}
        self.assertEqual(integration.active_run_session_id(db_row), 'launch-before-bind')
        self.assertEqual(integration.active_run_session_id({'active_batch': batch}), 'launch-before-bind')
        self.assertIsNone(integration.active_run_session_id({'active_run_session_id': run_sid, 'active_batch': None}))

        launch_sid = batch['launch_id']
        self.assertNotIn(launch_sid, self.board.sessions)
        self.board.followups[launch_sid] = {'status': 'needs_approval', 'bridge': bridge, 'approval': {'title': '继续'}}
        with patch.object(integration, 'integrator_row', return_value=db_row):
            match = Mock(**{'group.return_value': sid})
            routes.get_followup(handler, '', match)
            self.assertEqual(handler.send_json.call_args.args[1]['followup']['status'], 'needs_approval')
            handler.read_browser_json = Mock(return_value={'decision': 'accept'})
            routes.post_approval(handler, '', match)
            self.assertEqual(handler.send_json.call_args.args[0], 200)
            bridge.approval_reply.put_nowait.assert_called_once_with('accept')

    def test_deploy_prompt_requires_forced_install_and_restart_without_guard_prompt(self):
        self.add_merge('prompt-contract')
        self.dispatch()
        _, prompt = self.launched[0]
        self.assertIn('macos/scripts/install-app.sh --force', prompt)
        self.assertIn('App 已重启且服务已就绪', prompt)
        self.assertIn('严禁调用 ask_question 询问安装方式或退回 --wait-idle --detach 等待', prompt)
        self.assertIn('Tower 重启后会自动续跑', prompt)
        self.assertNotIn(integration._DEFERRED, prompt)
        self.assertIn(integration._FAILED, prompt)

    def test_settle_blocks_false_green_when_install_receipt_is_waiting_even_with_verified_marker(self):
        import os

        source = self.add_merge('receipt-waiting')
        self.dispatch()
        child, _ = self.launched[0]
        head = self.main_head()
        receipt_path = Path(self.data) / integration._PENDING_INSTALL_FILE
        receipt_path.write_text(json.dumps({
            'status': 'waiting',
            'pid': os.getpid(),
            'log': '/tmp/tower-install.log',
            'repo_root': str(self.repo),
            'version': '2.0.1',
            'started_at': time.time(),
            'completed_at': None,
            'error': None,
        }), encoding='utf-8')
        self.board.sessions[child]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer',
                          'text': f'已挂后台等待空闲安装\nTOWER_DEPLOY_VERIFIED {head}'}],
            'revision': 1,
        }):
            self.dispatch()
        batch = self.latest_batch()
        self.assertEqual(batch['state'], 'blocked')
        self.assertEqual(batch['deferred_install']['status'], 'waiting')
        self.assertEqual(batch['deferred_install']['source'], 'installer_receipt')
        self.assertEqual(batch['deferred_install']['pid'], os.getpid())
        self.assertIsNone(self.row()['last_deployed_commit'])
        self.assertEqual(self.row()['status'], 'blocked')
        self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'merged')
        self.assertIsNone(self.store.get_repo_lease(str(self.repo)))
        view = self.integrator_view()
        self.assertEqual(view['latest_batch']['deferred_install']['status'], 'waiting')

    def test_settle_blocks_false_green_on_deferred_marker_and_reply_signal(self):
        for name, final_text, expected_source in (
            ('marker-only', f'已启动后台等待空闲安装\n{integration._DEFERRED}', 'marker'),
            ('reply-signal-only', '已执行 install-app.sh --wait-idle --detach --log /tmp/install.log 等待活跃会话收尾。', 'reply_signal'),
        ):
            with self.subTest(name=name):
                source = self.add_merge(name)
                self.dispatch()
                child, _ = self.launched[-1]
                self.board.sessions[child]['status'] = 'completed'
                with patch.object(transcripts, 'read_raw_host_transcript', return_value={
                    'messages': [{'role': 'assistant', 'phase': 'final_answer', 'text': final_text}],
                    'revision': 1,
                }):
                    self.dispatch()
                batch = self.latest_batch()
                self.assertEqual(batch['state'], 'blocked')
                self.assertEqual(batch['deferred_install']['status'], 'waiting')
                self.assertEqual(batch['deferred_install']['source'], expected_source)
                self.assertIsNone(self.row()['last_deployed_commit'])
                self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'merged')
                integration.dismiss_blocker(self.board, self.row()['session_id'], {'batch_id': batch['batch_id']})

    def test_reconcile_auto_settles_deferred_install_when_receipt_becomes_ok(self):
        source = self.add_merge('auto-reconcile-ok')
        self.dispatch()
        child, _ = self.launched[0]
        receipt_path = Path(self.data) / integration._PENDING_INSTALL_FILE
        started = time.time()
        receipt_path.write_text(json.dumps({
            'status': 'waiting',
            'pid': 999999,
            'log': '/tmp/tower-install.log',
            'repo_root': str(self.repo),
            'version': '2.0.2',
            'started_at': started,
            'completed_at': None,
            'error': None,
        }), encoding='utf-8')
        self.board.sessions[child]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer',
                          'text': f'已挂后台等待安装\n{integration._DEFERRED}'}],
            'revision': 1,
        }):
            self.dispatch()
        blocked = self.latest_batch()
        self.assertEqual(blocked['state'], 'blocked')
        self.assertIsNone(self.row()['last_deployed_commit'])
        self.report_followup.assert_not_called()
        self.assertIsNone(self.store.get_worktree(source)['meta'].get('pending_post_deploy_continuation'))

        done_at = time.time()
        receipt_path.write_text(json.dumps({
            'status': 'ok',
            'pid': 999999,
            'log': '/tmp/tower-install.log',
            'repo_root': str(self.repo),
            'version': '2.0.2',
            'started_at': started,
            'completed_at': done_at,
            'error': None,
        }), encoding='utf-8')
        integration.reconcile_deployments(self.board)

        settled = self.latest_batch()
        self.assertEqual(settled['state'], 'settled')
        self.assertEqual(settled['message'], '本机后台空闲安装已完成并重启生效')
        self.assertIsNone(settled['error_detail'])
        self.assertEqual(settled['deferred_install']['status'], 'ok')
        self.assertEqual(self.row()['status'], 'idle')
        self.assertEqual(self.row()['last_deployed_commit'], settled['target_commit'])
        self.assertEqual(self.store.get_latest_integration_job(source)['state'], 'deployed')
        self.assertEqual(self.handoff(source)['state'], 'settled')
        pending = self.store.get_worktree(source)['meta']['pending_post_deploy_continuation']
        self.assertEqual(pending['mode'], 'report')
        self.report_followup.assert_called_once_with(
            self.board, source, integration._post_deploy_report_prompt(pending), pending['request_id'],
            task_kind='post_deploy_report',
        )
        self.assertIn('本机后台空闲安装已完成并重启生效', self.report_followup.call_args.args[2])

    def test_reconcile_updates_deferred_install_on_timeout_or_dead_pid(self):
        self.add_merge('reconcile-timeout')
        self.dispatch()
        child, _ = self.launched[0]
        receipt_path = Path(self.data) / integration._PENDING_INSTALL_FILE
        started = time.time()
        receipt_path.write_text(json.dumps({
            'status': 'waiting',
            'pid': 123456,
            'log': '/tmp/tower-install.log',
            'repo_root': str(self.repo),
            'started_at': started,
            'completed_at': None,
            'error': None,
        }), encoding='utf-8')
        self.board.sessions[child]['status'] = 'completed'
        with patch.object(transcripts, 'read_raw_host_transcript', return_value={
            'messages': [{'role': 'assistant', 'phase': 'final_answer',
                          'text': f'已挂后台等待安装\n{integration._DEFERRED}'}],
            'revision': 1,
        }):
            self.dispatch()

        with patch.object(integration, '_pid_alive', return_value=False):
            integration.reconcile_deployments(self.board)
        dead_batch = self.latest_batch()
        self.assertEqual(dead_batch['state'], 'blocked')
        self.assertEqual(dead_batch['deferred_install']['status'], 'failed')
        self.assertIn('进程已退出', dead_batch['message'])
        self.assertIsNone(self.row()['last_deployed_commit'])

        receipt_path.write_text(json.dumps({
            'status': 'blocked',
            'pid': 123456,
            'log': '/tmp/tower-install.log',
            'repo_root': str(self.repo),
            'started_at': started,
            'completed_at': time.time(),
            'error': '等待协同会话空闲超时',
        }), encoding='utf-8')
        integration.reconcile_deployments(self.board)
        timeout_batch = self.latest_batch()
        self.assertEqual(timeout_batch['state'], 'blocked')
        self.assertEqual(timeout_batch['deferred_install']['status'], 'blocked')
        self.assertIn('等待协同会话空闲超时', timeout_batch['message'])
        self.assertIsNone(self.row()['last_deployed_commit'])
