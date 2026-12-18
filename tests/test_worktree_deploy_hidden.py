from copy import deepcopy
import json
from pathlib import Path
import sys
from threading import RLock
from types import SimpleNamespace
import time
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import cli_continuations
import session_hosts

from tatai import paths
from tatai.core import events, session_search, teams, transcripts, worktree_integrator
from tatai.install.guards import list_active_team_runs
from tatai.storage.stores import WorktreeStore
from tatai.web import routes, summary
from tatai.web.handlers import followups
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture


class WorktreeDeployHiddenTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.parent = str(uuid.uuid4())
        self.child = str(uuid.uuid4())
        self.launch_id = str(uuid.uuid4())
        self.at = time.time() - 10
        self.row, self.checkout = self.create(self.parent)
        self.board = SimpleNamespace(
            lock=RLock(), worktree_store=self.store, sessions={}, followups={}, pending_cli_followups={},
            excluded_sessions=set(), rollout_paths={}, archived_sessions={}, read_markers={},
            bump_event_seq=Mock(),
        )
        self.parent_task = self.add_task(self.parent, cwd=self.checkout)
        self.child_task = self.add_task(self.child, status='running')

    def add_task(self, sid, *, cwd=None, status='completed', **fields):
        task = {
            'session_id': sid, 'cwd': str(cwd or self.repo), 'status': status, 'provider': 'codex',
            'observed_by_board': True, 'last_activity_at': self.at - 1, **fields,
        }
        self.board.sessions[sid] = task
        return task

    def queue(self, launch_id=None):
        self.store.update_worktree_meta(self.parent, {
            'deferred_deploy': {'requested': True, 'at': self.at},
            'deploy_handoff': {
                'state': 'queued', 'launch_id': launch_id or self.launch_id, 'at': self.at,
                'request_at': self.at, 'target_branch': 'main', 'merged_commit': 'merged-head',
            },
        })

    def finish(self, sid=None):
        handlers._finish_deploy_handoff(self.board, self.store, self.parent, self.launch_id,
                                        sid=sid or self.child)

    def test_troubleshoot_child_and_launch_placeholder_stay_hidden_after_restart(self):
        row = worktree_integrator.ensure_repo_integrator(self.store, self.repo)
        batch = {
            'batch_id': str(uuid.uuid4()), 'batch_seq': 1, 'kind': 'troubleshoot', 'state': 'running',
            'run_session_id': self.child, 'launch_id': self.launch_id,
            'batch_size': 0, 'target_branch': 'main', 'target_commit': 'test-head',
            'job_ids': [], 'source_sessions': [], 'sources': [], 'message': '排查中',
            'queued_at': self.at, 'started_at': self.at, 'completed_at': None, 'post_deploy_commit': None,
        }
        self.store.update_repo_integrator(str(self.repo), status='deploying', active_batch_id=batch['batch_id'],
                                         meta={**row['meta'], 'batches': [batch]})
        self.add_task(self.launch_id)
        for restart in (False, True):
            if restart:
                self.board.worktree_store = WorktreeStore(self.data)
            self.assertEqual(worktree_integrator.hidden_session_ids(self.board), {self.child, self.launch_id})
            self.assertEqual(worktree_integrator.integrator_parent(self.board, self.child), row['session_id'])
            visible = {task['session_id'] for task in session_search._visible_sessions(self.board, True)}
            self.assertNotIn(self.child, visible)
            self.assertNotIn(self.launch_id, visible)
            self.assertIn(self.parent, visible)

    def test_binding_hides_child_and_antigravity_placeholder_across_read_paths_and_restart(self):
        self.queue()
        handlers.WorktreeLaunch(self.board, {}, deployment=(self.parent, self.launch_id, {})).bind(self.child)
        self.finish()
        # Simulate a subsequent Antigravity deployment with an unresolved placeholder.
        later = str(uuid.uuid4())
        self.board.antigravity_launches = {later: {'worktree_deploy_source': self.parent}}
        self.add_task(later, worktree_deploy_source=self.parent)

        self.assertEqual(handlers.hidden_deploy_session_ids(self.board), {self.child, later})
        self.assertEqual(handlers.deploy_parent_for_session(self.board, later), self.parent)
        self.assertEqual([t['session_id'] for t in session_search._visible_sessions(self.board, True)], [self.parent])
        self.assertEqual([t['session_id'] for t in routes._session_summary_rows(self.board, is_local=True)], [self.parent])
        menu = summary.build_summary(self.board)
        self.assertEqual((menu['total_count'], menu['running_count']), (1, 1))
        snapshot = {}
        events.board_signature(self.board, transcript_snapshot=snapshot)
        self.assertEqual(set(snapshot), {self.parent})

        self.assertEqual([row['session_id'] for row in handlers.active_main_sessions(self.board, str(self.repo))],
                         [self.child])
        self.assertIn(self.child, self.board.sessions)
        self.assertNotIn(self.child, self.board.excluded_sessions)
        self.assertNotIn(self.child, cli_continuations.all_child_ids())
        self.assertFalse(self.child_task.get('is_team_worker'))

        del self.board.antigravity_launches
        del self.board.sessions[later]
        self.board.worktree_store = WorktreeStore(self.data)
        self.assertEqual(handlers.hidden_deploy_session_ids(self.board), {self.child})
        self.assertEqual(handlers.deploy_parent_for_session(self.board, self.child), self.parent)
        self.assertEqual([entry['session_id'] for entry in handlers.deploy_children_for_parent(self.board, self.parent)],
                         [self.child])

    def test_history_survives_a_second_deploy_and_stale_callbacks(self):
        self.queue()
        self.finish()
        self.finish()
        original = self.store.get_worktree(self.parent)['meta']['deploy_handoff']
        self.store.update_worktree_meta(self.parent, {
            'deploy_handoff': {**original, 'state': 'settled', 'post_deploy_commit': {'commit': 'local'}},
            'deferred_deploy': {'requested': True, 'at': self.at + 1},
        })
        row = handlers._queue_deploy_handoff(self.board, self.store, self.row, 'main', 'next-head')
        self.assertEqual(row['meta']['deploy_handoff']['state'], 'queued')
        # This test replays the old per-session launch protocol.
        legacy = dict(row['meta']['deploy_handoff'])
        legacy.pop('integrator_session_id', None)
        second = str(uuid.uuid4())
        self.launch_id = str(uuid.uuid4())
        self.store.update_worktree_meta(self.parent, {
            'deploy_handoff': {**legacy, 'launch_id': self.launch_id},
        })
        self.finish(second)
        entries = self.store.get_worktree(self.parent)['meta']['deploy_session_ids']
        self.assertEqual([entry['session_id'] for entry in entries], [self.child, second])
        self.assertEqual(entries[0]['post_deploy_commit'], {'commit': 'local'})
        self.assertEqual(handlers.hidden_deploy_session_ids(self.board), {self.child, second})

    def test_recover_pending_antigravity_launch_before_native_session_is_known(self):
        self.store.update_worktree(self.parent, host='antigravity')
        self.queue()
        self.board.worktree_store = WorktreeStore(self.data)
        handlers.reconcile_worktree_dispatch(self.board, {})
        request_id = 'launch_' + self.launch_id.replace('-', '')
        sidecar = handlers.antigravity_sidecar(self.board)
        self.assertEqual(sidecar.lookup_launch_request(request_id), self.launch_id)
        self.assertEqual(handlers.deploy_parent_for_session(self.board, self.launch_id), self.parent)
        self.assertTrue(routes.serialize_session_by_id(self.board, self.parent)['worktree_deploy_running'])

        self.board.antigravity_launches[self.launch_id]['session_id'] = self.child
        self.assertIn(self.child, handlers.hidden_deploy_session_ids(self.board))
        handlers.reconcile_pending_antigravity_launches(self.board)
        self.assertEqual(handlers.deploy_parent_for_session(self.board, self.child), self.parent)
        self.assertNotIn(self.parent, handlers._armed_deploy_handoffs(self.board))
        self.board.antigravity_launches.clear()
        self.assertIn(self.child, handlers.hidden_deploy_session_ids(self.board))

    def test_authoritative_antigravity_binding_replaces_tentative_deployment(self):
        self.queue()
        self.finish()
        authoritative = str(uuid.uuid4())
        self.add_task(authoritative, status='running', provider='antigravity')
        self.board.sessions.pop(self.child)
        self.board.antigravity_launches = {self.launch_id: {
            'worktree_deploy_source': self.parent, 'session_id': authoritative, 'bound_authoritative': True,
        }}
        handlers.finish_antigravity_launch(self.board, self.launch_id, sid=authoritative)
        self.assertEqual(handlers.active_deploy_child(self.board, self.parent), authoritative)
        self.assertEqual(handlers.hidden_deploy_session_ids(self.board), {self.launch_id, self.child, authoritative})
        self.board.sessions[authoritative]['status'] = 'completed'
        projected = routes.serialize_session_by_id(self.board, self.parent)
        self.assertEqual(projected['worktree_deploy_session_id'], authoritative)
        self.assertTrue(projected['worktree']['deploy_completed'])

    def test_deploy_activity_usage_and_unread_are_projected_on_parent(self):
        self.parent_task.update(total_tokens=11, total_usage={'input_tokens': 8})
        self.child_task.update(total_tokens=25, total_usage={'input_tokens': 20},
                               current_turn_tokens=25, turn_id='deployment-turn', stop_requested=True)
        self.queue()
        self.finish()
        self.board.read_markers[self.parent] = self.at
        self.board.mark_read = Mock(return_value=True)
        native = deepcopy(self.board.sessions)
        view = routes.serialize_session_by_id(self.board, self.parent)
        self.assertEqual((view['status'], view['worktree_deploy_running'], view['worktree_deploy_session_id']),
                         ('running', True, self.child))
        self.assertEqual((view['turn_id'], view['stop_requested'], view['current_turn_tokens']),
                         ('deployment-turn', True, 25))
        self.assertEqual((view['total_tokens'], view['total_usage']['input_tokens']), (36, 28))
        self.assertTrue(view['worktree']['deploy_running'])
        self.assertEqual(native, self.board.sessions)

        self.child_task.update(status='completed', completed_at=self.at + 4, stop_requested=False)
        view = routes.serialize_session_by_id(self.board, self.parent)
        self.assertEqual(view['status'], 'completed')
        self.assertEqual(view['worktree']['deploy_handoff']['state'], 'started')
        self.assertFalse(view['worktree_deploy_running'])
        self.assertTrue(view['worktree']['deploy_completed'])
        self.assertTrue(view['unread'])
        self.assertGreaterEqual(view['last_activity_at'], self.child_task['completed_at'])
        req = SimpleNamespace(server=self.board, read_browser_json=Mock(return_value={}), send_json=Mock())
        routes.post_read(req, '', Mock(**{'group.return_value': self.parent}))
        req.send_json.assert_called_once_with(200, {'ok': True})
        self.assertEqual([call.args[0] for call in self.board.mark_read.call_args_list], [self.parent, self.child])
        self.assertFalse(routes.serialize_session_by_id(self.board, self.parent)['unread'])

    def test_timeline_and_stamp_for_single_and_team_deployments(self):
        self.queue()
        self.finish()
        base = {'messages': [{'role': 'user', 'text': '实现并发布', 'timestamp': self.at - 2}], 'revision': 1}
        child = {'messages': [
            {'role': 'user', 'text': '【Tower 主干部署】内部提示', 'timestamp': self.at},
            {'role': 'assistant', 'phase': 'commentary', 'text': '构建', 'timestamp': self.at + 1},
            {'role': 'assistant', 'phase': 'final_answer', 'text': '发布完成', 'timestamp': self.at + 2},
        ], 'revision': 2}
        saved = deepcopy(child)
        for team in (False, True):
            with (
                self.subTest(team=team),
                patch.object(teams, 'has_team_history', return_value=team),
                patch.object(transcripts, 'read_raw_host_transcript', side_effect=(base, child)) as single,
                patch('tatai.core.team_orchestrator.read_team_transcript', side_effect=(base, child)) as multi,
            ):
                result = transcripts.read_transcript(self.board, self.parent)
                selected = multi if team else single
                self.assertEqual([call.args[1] for call in selected.call_args_list], [self.parent, self.child])
                self.assertNotIn('【Tower 主干部署】内部提示', [msg['text'] for msg in result['messages']])
                milestone = next(msg for msg in result['messages'] if msg.get('kind') == 'worktree_deploy_event')
                self.assertEqual((milestone['event_state'], milestone['merged_commit']), ('running', 'merged-head'))
                deployed = [msg for msg in result['messages'] if msg.get('worktree_deploy_child')]
                self.assertEqual([msg['phase'] for msg in deployed], ['commentary', 'final_answer'])
                self.assertTrue(all(msg['worktree_deploy_group'] == f'deploy:{self.child}' for msg in deployed))
                self.assertTrue(all(msg['worktree_deploy_branch'] == 'main' for msg in deployed))
                self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, self.parent, has_history=team))
        self.assertEqual(saved, child)
        before = events.content_stamp(self.board, self.parent_task)
        signature = events.board_signature(self.board)
        self.child_task['last_activity_at'] += 1
        self.assertNotEqual(events.content_stamp(self.board, self.parent_task), before)
        self.assertNotEqual(events.board_signature(self.board), signature)

    def test_settled_deployment_reuses_full_snapshot_until_a_dependency_changes(self):
        def write_answer(sid, text):
            log = self.data / f'{sid}.jsonl'
            log.write_text(json.dumps({
                'timestamp': '2026-12-18T10:00:00Z', 'type': 'response_item',
                'payload': {'type': 'message', 'role': 'assistant',
                            'content': [{'type': 'output_text', 'text': text}]},
            }) + '\n')
            self.board.rollout_paths[sid] = log

        write_answer(self.parent, 'work finished')
        write_answer(self.child, 'deployed before')
        self.queue()
        self.finish()
        transcripts.read_transcript(self.board, self.parent)
        self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, self.parent, has_history=False))

        self.child_task['status'] = 'completed'
        handoff = self.store.get_worktree(self.parent)['meta']['deploy_handoff']
        handoff = dict(handoff, state='settled', post_deploy_commit={'state': 'committing'})
        self.store.update_worktree_meta(self.parent, {'deploy_handoff': handoff})
        settled = transcripts.read_transcript(self.board, self.parent)
        with patch.object(transcripts, '_read_projected_transcript', side_effect=AssertionError('rebuilt full deployment')):
            cached = transcripts.cached_transcript_snapshot(self.board, self.parent, has_history=False)
            self.assertEqual(cached['result'], settled)
            self.assertEqual(transcripts.read_transcript(self.board, self.parent), settled)

        stamp = events.content_stamp(self.board, self.parent_task)
        write_answer(self.child, 'deployed update')
        self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, self.parent, has_history=False))
        updated = transcripts.read_transcript(self.board, self.parent)
        self.assertNotEqual(events.content_stamp(self.board, self.parent_task), stamp)
        self.assertIn('deployed update', [message['text'] for message in updated['messages']])

        self.store.update_worktree_meta(self.parent, {
            'deploy_handoff': dict(handoff, post_deploy_commit={'state': 'blocked'}),
        })
        commit_blocked = transcripts.read_transcript(self.board, self.parent)
        self.assertNotEqual(transcripts.transcript_prefix_sig_v2(updated['messages']),
                            transcripts.transcript_prefix_sig_v2(commit_blocked['messages']))

        self.store.update_worktree_meta(self.parent, {
            'deploy_handoff': dict(handoff, state='blocked', message='deployment blocked'),
        })
        self.assertIsNone(transcripts.cached_transcript_snapshot(self.board, self.parent, has_history=False))
        blocked = transcripts.read_transcript(self.board, self.parent)
        event = next(message for message in blocked['messages'] if message.get('kind') == 'worktree_deploy_event')
        self.assertEqual((event['event_state'], event['text']), ('blocked', 'deployment blocked'))

    def test_interrupt_prefers_native_parent_then_forwards_all_modes(self):
        old_sid = self.child
        with patch.object(session_hosts, 'DB', self.data / 'host-state.sqlite3'):
            self.child = session_hosts.register('claude', old_sid, str(self.repo))
        self.board.sessions.pop(old_sid)
        self.child_task = self.add_task(self.child, status='running', provider='claude')
        self.queue()
        self.finish()
        request = SimpleNamespace(server=self.board, handle_claude_stop=Mock(), send_json=Mock(),
                                  read_browser_json=Mock())
        with patch.object(session_hosts, 'DB', self.data / 'host-state.sqlite3'):
            for payload in ({}, {'cancel': True}, {'force': True}):
                request.read_browser_json.return_value = payload
                followups.FollowupHandlers.handle_interrupt(request, self.parent)
        self.assertEqual([call.args for call in request.handle_claude_stop.call_args_list], [(self.child,)] * 3)
        self.parent_task['status'] = 'running'
        followups.FollowupHandlers.handle_interrupt(request, self.parent)
        self.assertEqual(request.handle_claude_stop.call_count, 3)
        self.assertEqual(request.send_json.call_args.args[0], 409)

    def test_hidden_team_deployment_keeps_upgrade_guard_activity(self):
        self.queue()
        self.finish()
        teams.enable_team_session(self.child, {'id': 'hidden-deploy-team', 'roles': [
            {'id': 'lead', 'name': '主控', 'host': 'codex'},
        ]}, virtual_root=True)
        teams.update_team_state(self.child, status='running')
        self.child_task['is_team_root'] = True
        teams.append_ledger_entry(self.child, 'role_reply', '部署步骤', role_id='lead',
                                  meta={'turn_metrics': {'tokens': 21, 'input_tokens': 18}})
        self.assertIn(self.child, handlers.hidden_deploy_session_ids(self.board))
        self.assertIn(self.child, [row['session_id'] for row in list_active_team_runs(self.data)])
        projected = routes.serialize_session_by_id(self.board, self.parent)
        self.assertEqual(projected['total_tokens'], 21)
        self.assertEqual(projected['total_usage']['input_tokens'], 18)


    def test_stale_hidden_team_activity_does_not_block_main_checkout(self):
        self.queue()
        self.finish()
        teams.enable_team_session(self.child, {'id': 'hidden-deploy-team', 'roles': [
            {'id': 'lead', 'host': 'codex'},
        ]}, virtual_root=True)
        self.board.followups[self.child] = {'status': 'running'}
        teams.update_team_state(self.child, status='running')
        self.assertEqual([peer['session_id'] for peer in handlers.active_main_sessions(self.board, str(self.repo))],
                         [self.child])
        for status in ('stopped', 'failed', 'completed', 'paused_checkpoint'):
            with self.subTest(status=status):
                teams.update_team_state(self.child, status=status, checkpoint={
                    'kind': 'service_restart', 'checkpoint_id': 'expired', 'auto_resume_until': time.time() - 1,
                })
                self.assertFalse(handlers.deployment_turn_active(self.board, self.child))
                self.assertEqual(handlers.active_main_sessions(self.board, str(self.repo)), [])

    def test_completed_handoff_only_updates_its_own_integration_job(self):
        self.queue()
        old, new = [
            self.store.create_integration_job(
                turn, repo_root=self.repo, worktree_session_id=self.parent, bound_session_id=self.parent,
                turn_key=turn, branch_name=self.row['branch_name'], target_branch='main', state='merged',
                deploy_requested=turn == 'old',
            )
            for turn in ('old', 'new')
        ]
        current = self.store.get_worktree(self.parent)
        handoff = {**current['meta']['deploy_handoff'], 'integration_job_id': old['job_id']}
        self.store.update_worktree_meta(self.parent, {'deploy_handoff': handoff})
        self.finish()
        self.child_task['status'] = 'completed'
        self.store.set_settings({'auto_commit_main_after_deploy': False})
        handlers.dispatch_ready_worktree_auto_merges(self.board)
        self.assertEqual(self.store.get_integration_job(old['job_id'])['state'], 'deployed')
        self.assertEqual(self.store.get_integration_job(new['job_id'])['state'], 'merged')
        worktree = handlers.public_worktree(self.store.get_worktree(self.parent), store=self.store)
        self.assertEqual(worktree['latest_integration_job']['job_id'], new['job_id'])
        self.assertEqual(worktree['integration_stats'],
                         {'total': 2, 'merged': 1, 'deployed': 1, 'blocked': 0, 'skipped': 0, 'queued': 0})
