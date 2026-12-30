"""Bounded post-deploy DAG protocol and isolated callback transport regression."""
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai import paths
from tatai.core.prompts import editable_prompt
from tatai.core import team_orchestrator, teams, worktree_guard as guard
from tatai.core import worktree_integrator as integration
from tatai.web.handlers import worktree as handlers
from tests.test_worktree_core import GitWorktreeFixture


SID = '964d4244-848a-4ca8-8b95-81851ef8c738'


def handoff(steps=None, attrs='', summary='部署预发'):
    block = '' if steps is None else (
        '<tower-post-deploy-verify>' + json.dumps(steps, ensure_ascii=False)
        + '</tower-post-deploy-verify>'
    )
    return f'<tower-deploy-after-merge{attrs}>{summary}{block}</tower-deploy-after-merge>'


class PostDeployVerifyProtocolTests(unittest.TestCase):
    def test_single_step_defaults_and_clean_summary(self):
        text = handoff([{'to': '@checker', 'brief': '检查服务'}])
        parsed = guard.parse_worktree_deploy_handoff(text)
        self.assertEqual(parsed['rejected_reason'], '')
        self.assertEqual(parsed['summary'], '部署预发')
        self.assertEqual(parsed['post_verify'], [
            {'id': 'verify-1', 'to': 'checker', 'mode': 'ops', 'brief': '检查服务', 'depends_on': []},
        ])
        self.assertTrue(parsed['post_verify_auto_close'])
        self.assertFalse(parsed['continue_after_deploy'])
        decision = guard.parse_worktree_delivery_decision(text)
        self.assertEqual(decision['action'], 'deploy')
        self.assertEqual(decision['post_verify'], parsed['post_verify'])
        self.assertTrue(decision['post_verify_auto_close'])
        self.assertEqual(guard.strip_trailing_worktree_deploy_handoff_tag('已验证\n' + text), '已验证')

    def test_multistep_dag_supports_forward_reference_and_keeps_order(self):
        steps = [
            {'id': 'ui', 'to': 'browser', 'mode': 'review', 'brief': '界面验收',
             'depends_on': ['service'], 'effort': 'high'},
            {'id': 'service', 'mode': 'research', 'brief': '服务验收'},
            {'brief': '汇总', 'depends_on': ['service', 'ui']},
        ]
        parsed = guard.parse_worktree_deploy_handoff(handoff(steps, summary='部署预发\n'))
        self.assertEqual(parsed['rejected_reason'], '')
        self.assertEqual([s['id'] for s in parsed['post_verify']], ['ui', 'service', 'verify-3'])
        self.assertEqual(parsed['summary'], '部署预发')

    def test_auto_close_default_and_explicit_boolean_values(self):
        for steps in (None, [{'brief': '验真'}]):
            for continuation in ('', ' continue="true"', ' continue="false"'):
                with self.subTest(steps=steps, continuation=continuation):
                    parsed = guard.parse_worktree_deploy_handoff(handoff(steps, continuation))
                    self.assertEqual(parsed['post_verify_auto_close'], bool(steps) and continuation != ' continue="true"')
                for value in ('true', 'false', '1', '0', 'yes', 'no'):
                    with self.subTest(steps=steps, continuation=continuation, value=value):
                        parsed = guard.parse_worktree_deploy_handoff(handoff(steps, continuation + f' auto_close="{value}"'))
                        self.assertEqual(parsed['post_verify_auto_close'], value in {'true', '1', 'yes'})
        duplicate = guard.parse_worktree_deploy_handoff(handoff([{'brief': '验真'}], ' auto_close="true" auto_close="false"'))
        self.assertEqual(duplicate['rejected_reason'], 'duplicate_auto_close')
        invalid = guard.parse_worktree_deploy_handoff(handoff([{'brief': '验真'}], ' auto_close="maybe"'))
        self.assertEqual(invalid['rejected_reason'], 'invalid_auto_close')

    def test_invalid_steps_are_rejected_closed(self):
        invalid = [
            [], {}, ['not an object'], [{'brief': '验真', 'mode': 'code'}],
            [{'brief': '验真', 'unknown': True}], [{'brief': '验真'}] * 7,
            [{'id': 'a', 'brief': 'A', 'depends_on': ['b']}, {'id': 'b', 'brief': 'B', 'depends_on': ['a']}],
            [{'id': 'a', 'brief': 'A', 'depends_on': ['a']}],
            [{'brief': '验真', 'depends_on': ['missing']}],
            [{'brief': '验真', 'depends_on': 'verify-1'}],
            [{'brief': '验真', 'depends_on': [1]}],
            [{'id': 'x', 'brief': 'A'}, {'id': 'x', 'brief': 'B'}],
            [{'id': 'a b', 'brief': 'A'}], [{'id': 'x' * 65, 'brief': 'A'}],
            [{'id': '', 'brief': 'A'}], [{'brief': ''}], [{'brief': ' ' * 2}],
            [{'brief': 'x' * 1201}], [{'to': '@', 'brief': 'A'}],
            [{'to': 'x' * 65, 'brief': 'A'}], [{'brief': 'A', 'effort': 'xhigh'}],
            [{'brief': 'A', 'mode': []}], [{'brief': 'A', 'effort': []}],
        ]
        for steps in invalid:
            with self.subTest(steps=steps):
                parsed = guard.parse_worktree_deploy_handoff(handoff(steps))
                self.assertEqual(parsed['rejected_reason'], 'invalid_post_verify')
                self.assertEqual(parsed['summary'], '')
                self.assertEqual(parsed['post_verify'], [])
                self.assertEqual(guard.parse_worktree_delivery_decision(handoff(steps))['action'], 'hold')

    def test_malformed_json_blocks_and_placeholder_summary(self):
        for payload in ('not-json', '[{"brief":"A","brief":"B"}]'):
            text = handoff().replace('部署预发', '部署预发<tower-post-deploy-verify>' + payload + '</tower-post-deploy-verify>')
            self.assertEqual(guard.parse_worktree_deploy_handoff(text)['rejected_reason'], 'invalid_post_verify')
        valid_block = '<tower-post-deploy-verify>[{"brief":"验真"}]</tower-post-deploy-verify>'
        for block in (valid_block * 2, '<tower-post-deploy-verify>[]', '</tower-post-deploy-verify>',
                      '<tower-post-deploy-verify>' + valid_block + '</tower-post-deploy-verify>',
                      '<tower-post-deploy-verify bad="x">[]</tower-post-deploy-verify>'):
            text = handoff().replace('部署预发', '部署预发' + block)
            self.assertEqual(guard.parse_worktree_deploy_handoff(text)['rejected_reason'], 'invalid_post_verify')
        self.assertEqual(guard.parse_worktree_deploy_handoff(handoff([{'brief': '验真'}], summary='部署要求摘要'))['rejected_reason'],
                         'placeholder_summary')
        self.assertEqual(guard.parse_worktree_deploy_handoff(handoff([{'brief': '验真'}], summary=''))['rejected_reason'],
                         'placeholder_summary')

    def test_legacy_handoffs_and_old_new_guidance_remain_compatible(self):
        for attrs, continuing in (('', False), (' continue="true"', True), (' continue="false"', False)):
            parsed = guard.parse_worktree_deploy_handoff(handoff(attrs=attrs))
            self.assertEqual(parsed['summary'], '部署预发')
            self.assertEqual(parsed['continue_after_deploy'], continuing)
            self.assertEqual(parsed['post_verify'], [])
            self.assertFalse(parsed['post_verify_auto_close'])
            self.assertEqual(integration._callback_mode(parsed), 'continue' if continuing else 'report')
        old = guard._PREVIOUS_MERGE_ONLY_HANDOFF_GUIDANCE + guard._APP_DISTRIBUTION_HANDOFF_GUIDANCE
        for guidance in (old, guard.MERGE_ONLY_HANDOFF_GUIDANCE):
            self.assertIn(guard.WORKTREE_DEPLOY_NOTICE + guidance, guard.WORKTREE_DEPLOY_CONSTRAINTS)
            text = guard.WORKTREE_DEPLOY_NOTICE + guidance + '\n继续检查'
            self.assertEqual(editable_prompt(text), '继续检查')


class PostDeployVerifyTransportTests(GitWorktreeFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.store.set_settings({'auto_commit_main_after_deploy': False, 'sync_remote_before_deploy': False})
        _, checkout = self.create(SID)
        self.board = SimpleNamespace(
            worktree_store=self.store, lock=threading.RLock(),
            sessions={SID: {'session_id': SID, 'status': 'completed', 'provider': 'codex', 'cwd': str(checkout)}},
            followups={}, pending_cli_followups={}, bump_event_seq=Mock(), record_followup_request=Mock(),
        )
        handlers.arm_worktree_auto_merge(self.board, SID, record=self.record(), prompt='修复预发问题')

    def record(self):
        return self.store.get_worktree(SID)

    def test_record_source_callback_and_team_flush_preserve_complete_payload_once(self):
        parsed = guard.parse_worktree_deploy_handoff(handoff([
            {'id': 'service', 'brief': '检查服务'},
            {'id': 'ui', 'brief': '界面截图', 'mode': 'review', 'depends_on': ['service']},
        ]))
        parsed['role_id'] = 'custom-lead'
        handlers._record_agent_deploy_handoff(self.board, SID, self.store, self.record(), {}, parsed=parsed)
        request = self.record()['meta']['deferred_deploy']
        expected = {'post_verify': parsed['post_verify'], 'post_verify_auto_close': True,
                    'continue_after_deploy': False, 'handoff_role_id': 'custom-lead'}
        self.assertEqual(request['post_verify'], expected['post_verify'])
        source = integration._source(self.board, self.record(), handoff={'request': request})
        self.assertEqual(source['post_verify'], expected['post_verify'])
        self.assertTrue(source['post_verify_auto_close'])
        self.assertEqual(source['role_id'], 'custom-lead')
        self.assertEqual(integration._callback_mode(source['request']), 'continue')
        callback = {'batch_id': 'verify-chain', 'batch_seq': 1, 'batch_state': 'settled', 'mode': 'continue', 'state': 'pending'}
        pending = integration._callback_delivery(self.record(), SID, callback, {**source['handoff'], 'message': '部署成功'})
        for key, value in expected.items():
            self.assertEqual(pending[key], value)
        self.store.update_worktree_meta(SID, {'pending_post_deploy_continuation': pending})
        with patch.object(teams, 'is_team_session', return_value=True), \
                patch.object(team_orchestrator, 'start_team_turn') as start:
            integration.flush_pending_post_deploy_continuations(self.board)
            integration.flush_pending_post_deploy_continuations(self.board)
        start.assert_called_once()
        sent = start.call_args.kwargs
        for key, value in expected.items():
            self.assertEqual(sent['user_meta'][key], value)
        self.assertEqual(sent['system_trigger']['kind'], 'post_deploy_continue')

    def test_implicit_source_cannot_arm_a_verify_chain(self):
        source = integration._source(self.board, self.record(), implicit=True, handoff={'request': {
            'continue_after_deploy': True, 'post_verify': [{'id': 'v', 'brief': '验真'}], 'post_verify_auto_close': True,
        }})
        self.assertFalse(source['continue_after_deploy'])
        self.assertEqual(source['post_verify'], [])
        self.assertEqual(source['request']['post_verify'], [])
        self.assertFalse(source['request']['continue_after_deploy'])
        self.assertEqual(integration._callback_mode(source['request']), 'report')

    def test_authorization_accepts_chain_but_not_legacy_report_or_invalid_chain(self):
        with patch.object(handlers, '_auto_merge_enabled', return_value=True), \
                patch.object(handlers, '_auto_deploy_enabled', return_value=True), \
                patch.object(handlers, '_has_explicit_deploy_intent', return_value=True), \
                patch.object(handlers, '_decide_deploy_handoff', return_value=(None, None)):
            for text, accepted in ((handoff([{'brief': '验真'}]), True), (handoff(), False),
                                   (handoff(attrs=' continue="true"'), True),
                                   (handoff([{'brief': '验真', 'mode': 'code'}]), False)):
                with self.subTest(text=text):
                    self.assertEqual(handlers.is_authorized_deploy_continue_handoff(
                        self.board, SID, text, checkout=self.record()), accepted)

    def test_chain_rejection_requests_feedback(self):
        parsed = guard.parse_worktree_deploy_handoff(handoff([{'brief': '验真'}]))
        with patch.object(handlers, '_decide_deploy_handoff', return_value=('auto_deploy_disabled', '禁止部署')), \
                patch.object(handlers, '_record_delivery_warning') as warning:
            handlers._record_agent_deploy_handoff(self.board, SID, self.store, self.record(), {}, parsed=parsed)
        self.assertTrue(warning.call_args.kwargs['continue_requested'])


if __name__ == '__main__':
    unittest.main()
