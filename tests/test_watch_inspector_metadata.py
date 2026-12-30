"""Watch inspector metadata and continuation payloads, using an isolated ledger."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core import schedule_store as store, turn_triggers as triggers
from tatai.storage.conn_pool import close_pooled_connections


class WatchInspectorMetadataTests(unittest.TestCase):
    def test_inspector_valid_values_and_defaults(self):
        for value, expected in ((None, None), ('', None), ('   ', None),
                                (' worker ', 'worker'), ('x' * 64, 'x' * 64)):
            with self.subTest(value=value):
                meta = store._watch_metadata({'inspector_role_id': value}, None)
                self.assertEqual(meta['inspector_role_id'], expected)
                self.assertIs(meta['disable_light_inspector'], False)
        self.assertIsNone(store._watch_metadata({}, None)['inspector_role_id'])

    def test_inspector_invalid_values(self):
        for value in (0, True, [], {}, 'x' * 65, 'worker\nother', 'worker\r', '\n'):
            with self.subTest(value=value), self.assertRaises(store.ScheduleValidationError):
                store._watch_metadata({'inspector_role_id': value}, None)

    def test_disable_requires_exact_bool(self):
        for value in (True, False):
            self.assertIs(store._watch_metadata({'disable_light_inspector': value}, None)
                          ['disable_light_inspector'], value)
        for value in (None, 0, 1, 'true', [], {}):
            with self.subTest(value=value), self.assertRaises(store.ScheduleValidationError):
                store._watch_metadata({'disable_light_inspector': value}, None)

    def test_patch_preserves_previous_and_allows_reset(self):
        previous = {'inspector_role_id': 'worker', 'disable_light_inspector': True,
                    'team_inspector_role_id': 'saved', 'summary': 'unchanged'}
        before = deepcopy(previous)
        meta = store._watch_metadata({}, previous)
        for key, value in previous.items():
            self.assertEqual(meta[key], value)
        reset = store._watch_metadata({'inspector_role_id': None,
                                      'disable_light_inspector': False}, previous)
        self.assertIsNone(reset['inspector_role_id'])
        self.assertIs(reset['disable_light_inspector'], False)
        self.assertEqual(previous, before)
        with self.assertRaises(store.ScheduleValidationError):
            store._watch_metadata({'team_inspector_role_id': 'private'}, previous)

    def test_mark_handoff_persists_inspector_and_keeps_legacy_calls(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(paths, 'DATA_DIR', Path(directory)):
            try:
                job = store.create_job(dict(
                    name='isolated watch', job_kind='async_watch', target_kind='session_followup',
                    interval_seconds=180, target_config=dict(session_id='session-1', prompt='check'),
                    watch_meta={'inspector_role_id': 'configured', 'disable_light_inspector': True},
                ), now=1000)
                updated = store.mark_watch_handoff(
                    job['job_id'], at=1001, team_controller_role_id='controller',
                    team_escalated_to_coordinator=True, team_inspector_role_id=' saved-worker ',
                )
                self.assertEqual(updated['watch_meta']['team_inspector_role_id'], 'saved-worker')
                stored = store.get_job(job['job_id'])['watch_meta']
                self.assertEqual(stored['team_inspector_role_id'], 'saved-worker')
                self.assertEqual(stored['team_controller_role_id'], 'controller')
                self.assertIs(stored['team_escalated_to_coordinator'], True)
                for value in (None, '', '  ', 123):
                    updated = store.mark_watch_handoff(job['job_id'], at=1002,
                                                      team_inspector_role_id=value)
                    self.assertEqual(updated['watch_meta']['team_inspector_role_id'], 'saved-worker')
                self.assertEqual(store.mark_watch_handoff(job['job_id'], at=1003)
                                 ['watch_meta']['handoff_at'], 1003)
            finally:
                close_pooled_connections()

    def test_async_trigger_inspector_priority_and_fallback(self):
        for meta, expected in (
            ({'inspector_role_id': ' explicit ', 'team_inspector_role_id': 'saved'}, 'explicit'),
            ({'team_inspector_role_id': ' saved '}, 'saved'),
            ({'inspector_role_id': None, 'team_inspector_role_id': 'saved'}, 'saved'),
            ({'inspector_role_id': '', 'team_inspector_role_id': 'saved'}, 'saved'),
        ):
            with self.subTest(meta=meta):
                before = deepcopy(meta)
                payload = triggers.build_async_watch_trigger(
                    {'watch_meta': meta}, {}, prompt='check', context={'watch_trigger': 'periodic_check'})
                self.assertEqual(payload['team_inspector_role_id'], expected)
                self.assertEqual(payload['watch_mode'], 'periodic')
                self.assertEqual(meta, before)

    def test_async_trigger_opt_out_and_legacy_shape(self):
        for value in (True, False, None, 1, 'true'):
            payload = triggers.build_async_watch_trigger(
                {'watch_meta': {'disable_light_inspector': value}}, {}, prompt='', context={})
            self.assertEqual('disable_light_inspector' in payload, value is True)
        payload = triggers.build_async_watch_trigger({}, {}, prompt='', context={})
        self.assertNotIn('team_inspector_role_id', payload)
        self.assertNotIn('disable_light_inspector', payload)

    def test_post_deploy_verification_passthrough(self):
        chain = [{'id': 'api', 'target_role': 'worker', 'mode': 'ops'}]
        pending = dict(post_verify=chain, post_verify_auto_close=True,
                       continue_after_deploy=True, handoff_role_id=' controller ',
                       batch_seq=4, batch_state='settled', receipt=['ok'])
        before = deepcopy(pending)
        payload = triggers.build_post_deploy_continue_trigger(pending, prompt='verify')
        self.assertIs(payload['post_verify'], chain)
        self.assertIs(payload['post_verify_auto_close'], True)
        self.assertIs(payload['continue_after_deploy'], True)
        self.assertEqual(payload['handoff_role_id'], 'controller')
        self.assertEqual(payload['prompt'], 'verify')
        self.assertEqual(payload['raw_context'], ['ok'])
        self.assertEqual(pending, before)
        defaults = triggers.build_post_deploy_continue_trigger({'post_verify': chain})
        self.assertIs(defaults['post_verify_auto_close'], False)
        self.assertIs(defaults['continue_after_deploy'], False)
        self.assertEqual(defaults['handoff_role_id'], '')
        converted = triggers.build_post_deploy_continue_trigger(dict(
            post_verify=chain, post_verify_auto_close=1, continue_after_deploy='', handoff_role_id=123))
        self.assertIs(converted['post_verify_auto_close'], True)
        self.assertIs(converted['continue_after_deploy'], False)
        self.assertEqual(converted['handoff_role_id'], '')

    def test_post_deploy_absent_or_invalid_chain_preserves_legacy_shape(self):
        baseline = triggers.build_post_deploy_continue_trigger({'batch_seq': 4})
        for value in (None, [], {}, 'invalid', ({'id': 'api'},)):
            with self.subTest(value=value):
                payload = triggers.build_post_deploy_continue_trigger(dict(
                    batch_seq=4, post_verify=value, post_verify_auto_close=True,
                    continue_after_deploy=True, handoff_role_id='controller'))
                self.assertEqual(payload, baseline)


if __name__ == '__main__':
    unittest.main()
