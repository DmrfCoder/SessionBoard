"""Structured events emitted when a completed deployment wakes its source session."""
from pathlib import Path
import sys
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import dispatch, team_orchestrator, teams, transcripts, turn_triggers, worktree_integrator
from tests.test_worktree_core import GitWorktreeFixture

SID = '3689ded3-aad7-4c8f-bcdf-e84e49127691'


class WorktreeDeployTriggerTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.create(SID)
        self.board = SimpleNamespace(
            lock=RLock(), sessions={SID: {'session_id': SID, 'provider': 'codex', 'status': 'completed'}},
            worktree_store=self.store, followups={}, pending_cli_followups={},
            bump_event_seq=Mock(), record_followup_request=Mock(),
        )

    def pending(self, mode):
        pending = {
            'batch_id': f'batch-{mode}', 'batch_seq': 1, 'batch_state': 'settled', 'mode': mode,
            'session_id': SID, 'request_id': f'worktree_deploy_{mode}', 'receipt': ['线上健康检查通过'],
        }
        self.store.update_worktree_meta(SID, {'pending_post_deploy_continuation': pending})
        return pending

    def test_single_model_continuation_records_before_dispatch_and_projects_event(self):
        pending = self.pending('continue')
        request_id = pending['request_id']
        visible = []

        def send(board, sid, prompt, sent_id, *, task_kind):
            visible.append(turn_triggers.load_session_triggers(sid, [sent_id], data_dir=self.data))

        with patch.object(dispatch, 'dispatch_worktree_internal_followup', side_effect=send) as launch:
            worktree_integrator.flush_pending_post_deploy_continuations(self.board)
            worktree_integrator.flush_pending_post_deploy_continuations(self.board)
        prompt = worktree_integrator._post_deploy_prompt(pending)
        launch.assert_called_once_with(self.board, SID, prompt, request_id, task_kind='post_deploy_continue')
        stored, = visible
        trigger = stored[request_id]
        self.assertEqual(trigger['prompt'], prompt)
        raw = {'messages': [{'role': 'user', 'text': prompt, 'request_id': request_id}], 'revision': 0}
        with patch.object(transcripts, 'read_raw_host_transcript', return_value=raw):
            event, = transcripts.read_transcript(self.board, SID)['messages']
        self.assertEqual((event['role'], event['kind']), ('event', 'system_trigger'))
        self.assertEqual(event['trigger'], trigger)

    def test_team_continuation_is_structured_and_report_stays_silent(self):
        for mode in ('continue', 'report'):
            with self.subTest(mode=mode):
                pending = self.pending(mode)
                with patch.object(teams, 'is_team_session', return_value=True), \
                     patch.object(team_orchestrator, 'start_team_turn') as start:
                    worktree_integrator.flush_pending_post_deploy_continuations(self.board)
                start.assert_called_once()
                sent = start.call_args.kwargs
                recorded = turn_triggers.load_session_triggers(SID, [pending['request_id']], data_dir=self.data)
                if mode == 'continue':
                    trigger = recorded[pending['request_id']]
                    self.assertEqual(trigger['kind'], 'post_deploy_continue')
                    self.assertEqual(sent['system_trigger'], trigger)
                    self.assertEqual(sent['prompt'], trigger['prompt'])
                else:
                    self.assertEqual(recorded, {})
                    self.assertNotIn('system_trigger', sent)
                    self.assertFalse(sent['record_user_entry'])
                    self.assertTrue(sent['turn_read_only'])
