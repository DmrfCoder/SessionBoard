"""Bounded latest-message windows, replay and backwards paging regressions."""
import ast
import sys
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
import zlib
from unittest.mock import Mock, patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core import transcripts, teams
from tatai.web import routes

SID = '11111111-1111-4111-8111-111111111111'


def history(count=240):
    return [{'role': 'user' if i % 10 == 0 else 'assistant', 'text': str(i)} for i in range(count)]


def team(kind, **meta):
    return {'role': 'assistant', 'text': kind, 'team_meta': dict(kind=kind, **meta)}


class WindowProtocolTests(unittest.TestCase):
    def test_prefix_v2_preserves_legacy_vector_without_inline_images(self):
        message = {
            'role': 'assistant', 'reply_source': 'cli', 'phase': 'final_answer',
            'kind': 'worktree_deploy_event', 'request_id': 'req-1', 'images': [{}],
            'tool_steps': [{}, {}], 'asks_question': True, 'worktree_conflict_child': True,
            'worktree_conflict_state': 'running', 'worktree_conflict_manual': True,
            'worktree_conflict_attempt': 0, 'worktree_deploy_child': True,
            'event_state': 'queued', 'event_kind': 'deploy', 'dismissed': True,
            'post_deploy_commit': {'status': 'saved', 'commit': 'abc'},
            'trigger': {'kind': 'workflow'},
            'team_meta': {'kind': 'role_reply', 'role_id': 'lead', 'is_intermediate': False,
                          'status': 'done', 'resolved': True, 'gate_verdict': 'pass',
                          'checkpoint_kind': 'stage_confirm', 'alert_id': 'alert-1',
                          'resolution': 'fixed'},
            'text': '发🚀',
        }
        expected = 'v2:2:3:739c8cc1:57f5a307'
        self.assertEqual(transcripts.transcript_prefix_sig_v2([message, None]), expected)
        for value in ([], None, {}, 'invalid', [None, 'invalid']):
            with self.subTest(inline_images=value):
                self.assertEqual(transcripts.transcript_prefix_sig_v2(
                    [dict(message, inline_images=value), None]), expected)

    def test_prefix_v2_fingerprints_inline_sources_and_urls(self):
        message = {'role': 'assistant', 'text': '截图🚀'}
        ref = {'source': './截图.png', 'url': '/api/sessions/visible/images/0'}
        mapped = dict(message, inline_images=[ref])
        original = transcripts.transcript_prefix_sig_v2([message])
        signature = transcripts.transcript_prefix_sig_v2([mapped])
        self.assertNotEqual(signature, original)
        self.assertEqual(signature.split(':')[:3], original.split(':')[:3])
        for key, value in (('source', './other.png'), ('url', '/api/sessions/visible/images/1')):
            with self.subTest(field=key):
                changed = dict(message, inline_images=[dict(ref, **{key: value})])
                self.assertNotEqual(transcripts.transcript_prefix_sig_v2([changed]), signature)
        self.assertEqual(transcripts.transcript_prefix_sig_v2(
            [dict(message, inline_images=[None, ref, 'invalid'])]), signature)
        self.assertEqual(transcripts.transcript_prefix_sig_v2(
            [dict(message, inline_images=[dict(ref, unused='ignored')])]), signature)
        self.assertNotEqual(transcripts.transcript_prefix_sig_v2(
            [dict(message, inline_images=[ref, ref])]), signature)

    def test_prefix_v2_inline_mapping_works_in_ast_only_sandbox(self):
        source = Path(transcripts.__file__)
        tree = ast.parse(source.read_text(encoding='utf-8'))
        tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {'_signature_bool', 'transcript_prefix_sig_v2'}]
        scope = {'zlib': zlib}
        exec(compile(tree, str(source), 'exec'), scope)
        messages = [{'role': 'assistant', 'text': '截图🚀', 'inline_images': [
            {'source': './截图.png', 'url': '/api/sessions/visible/images/0'}, None]}]
        self.assertEqual(scope['transcript_prefix_sig_v2'](messages),
                         transcripts.transcript_prefix_sig_v2(messages))

    def test_folded_process_classification_respects_visible_boundaries(self):
        folded = [team(kind) for kind in ('handoff', 'plan', 'system', 'probe_wait_rejected', 'role_live')]
        folded += [team('gate', gate_verdict='PASS'), team('gate', gate_verdict='REJECT'),
                   team('role_reply', is_intermediate=True), team('checkpoint', checkpoint_kind='service_restart'),
                   {'role': 'assistant', 'tool_only': True}, {'role': 'assistant', 'phase': 'analysis'},
                   {'worktree_conflict_child': True}, {'worktree_deploy_child': True}]
        visible = [None, 'text', {'role': 'user', 'tool_only': True}, team('role_reply'),
                   dict(team('role_live'), phase='final_answer'), team('gate', gate_verdict='WAIT'),
                   dict(team('handoff'), asks_question=True), team('checkpoint', checkpoint_kind='review')]
        boundaries = ('design_confirm', 'mode_divider', 'user_confirmation', 'error',
                      'worktree_deploy_event', 'worktree_integration_event', 'async_review_alert',
                      'stage_duration_notice', 'stage_budget_bypassed', 'l4_archive_blocked',
                      'probe_wait_start', 'probe_wait_done', 'system_trigger')
        visible += [team(kind) for kind in boundaries]
        visible += [dict(team('system'), kind=kind) for kind in boundaries]
        for message in folded:
            self.assertTrue(transcripts._is_folded_process_message(message), message)
        for message in visible:
            self.assertFalse(transcripts._is_folded_process_message(message), message)

    def test_silent_watch_and_compaction_do_not_consume_visible_floor(self):
        for message in ({'role': 'assistant', 'watch_silent_in_progress': True},
                        {'role': 'user', 'watch_silent_in_progress': True},
                        {'role': 'assistant', 'kind': 'compaction', 'phase': 'final_answer'}):
            self.assertTrue(transcripts._is_folded_process_message(message), message)
        for value in (False, None, 'true', 1):
            message = {'role': 'assistant', 'watch_silent_in_progress': value}
            self.assertFalse(transcripts._is_folded_process_message(message), message)
        dialogue = [{'role': 'user' if i % 2 == 0 else 'assistant', 'text': str(i)} for i in range(9)]
        process = [{'role': 'assistant', 'watch_silent_in_progress': True},
                   {'role': 'assistant', 'kind': 'compaction', 'phase': 'final_answer'}]
        messages = dialogue + process * 45
        for window in (transcripts.transcript_tail_window({'messages': messages}, 40),
                       transcripts.transcript_before_page({'messages': messages}, len(messages), 40)):
            self.assertEqual(window['start'], 2)
            self.assertEqual(window['messages'], messages[2:])

    def test_folded_tail_and_before_expand_visible_dialogue_and_align_turn(self):
        dialogue = [{'role': 'user' if i % 2 == 0 else 'assistant', 'text': str(i)} for i in range(9)]
        for count in (38, 70, 90):
            with self.subTest(count=count):
                process = [team('system'), team('handoff'), {'worktree_conflict_child': True},
                           {'worktree_deploy_child': True}, team('checkpoint', checkpoint_kind='service_restart')]
                messages = dialogue + [process[i % len(process)] for i in range(count)]
                data = {'messages': messages}
                tail = transcripts.transcript_tail_window(data, 40)
                page = transcripts.transcript_before_page({'messages': messages + history(10)}, len(messages), 40)
                for window in (tail, page):
                    self.assertEqual(window['start'], 2)
                    self.assertEqual(window['messages'], messages[2:])
                    self.assertGreaterEqual(sum(not transcripts._is_folded_process_message(m)
                                                for m in window['messages']), 6)
                for window in (transcripts.transcript_tail_window(data, 40, max_tail=80),
                               transcripts.transcript_before_page(data, len(messages), 40, max_limit=80)):
                    self.assertEqual(window['start'], transcripts._bounded_window_start(messages, len(messages), 40, 80))
                self.assertEqual(transcripts.transcript_tail_window(data, 40, align_turn=False)['start'], len(messages) - 40)

    def test_folded_extension_hard_cap_and_beginning(self):
        messages = history(10) + [team('system') for _ in range(300)]
        for window in (transcripts.transcript_tail_window({'messages': messages}, 40),
                       transcripts.transcript_before_page({'messages': messages}, len(messages), 40)):
            self.assertEqual(window['start'], len(messages) - 240)
            self.assertEqual(len(window['messages']), 240)
        short = [{'role': 'user'}] + [team('system') for _ in range(90)]
        self.assertEqual(transcripts.transcript_tail_window({'messages': short}, 40)['start'], 0)
        self.assertEqual(len(transcripts.transcript_tail_window({'messages': messages}, 2)['messages']), 12)

    def test_tail_alignment_and_bound(self):
        data = {'messages': history(245), 'revision': 7}
        window = transcripts.transcript_tail_window(data, 40)
        self.assertEqual(window['start'], 200)
        self.assertEqual(window['window_start'], 200)
        self.assertEqual(window['total'], 245)
        self.assertTrue(window['has_more'])
        self.assertTrue(window['window_reset'])
        self.assertEqual(window['revision'], 7)
        messages = [{'role': 'assistant'} for _ in range(300)]
        messages[179] = {'role': 'user'}
        window = transcripts.transcript_tail_window({'messages': messages}, 40)
        self.assertEqual(window['start'], 260)
        messages[220] = {'kind': 'mode_divider'}
        self.assertEqual(transcripts.transcript_tail_window({'messages': messages}, 40)['start'], 220)
        self.assertEqual(transcripts.transcript_tail_window({'messages': messages}, 40, max_tail=50)['start'], 260)

    def test_shrink_replays_tail_without_full_reset(self):
        messages = history(200) + [team('role_reply'), team('handoff'), team('role_reply')]
        data = transcripts.transcript_window_since({'messages': messages}, 208,
                                                  window_start=160, max_delta=80, tail_fallback=40)
        self.assertEqual(data['start'], 202)
        self.assertEqual(data['messages'], messages[202:])
        self.assertNotIn('window_reset', data)
        self.assertEqual(data['window_sig'], transcripts.transcript_prefix_sig_v2(messages[160:202]))
        self.assertNotIn('prefix_sig', data)

    def test_stale_and_drifted_window_reset_same_response(self):
        messages = history(245)
        for since, ws in ((20, 0), (245, 244), (300, 280)):
            data = transcripts.transcript_window_since({'messages': messages}, since,
                                                      window_start=ws, max_delta=80, tail_fallback=40)
            self.assertTrue(data['window_reset'])
            self.assertEqual(data['start'], 200)
            self.assertEqual(data['messages'], messages[200:])

    def test_reply_reclassification_includes_adjacent_previous_reply(self):
        for kind in ('handoff', 'gate', 'role_reply'):
            messages = history(10) + [team('role_reply', is_intermediate=True), team('system'),
                                      team(kind), team('role_live'), team('system')]
            self.assertEqual(transcripts._team_incremental_start(messages, 14), 10)
            data = transcripts.transcript_window_since({'messages': messages}, 15, window_start=5)
            self.assertEqual(data['start'], 10)
            self.assertTrue(data['messages'][0]['team_meta']['is_intermediate'])
        for boundary in ({'role': 'user'}, {'kind': 'system_trigger', 'role': 'event'}, {'kind': 'mode_divider'}):
            messages = [team('role_reply'), boundary, team('gate')]
            self.assertEqual(transcripts._team_incremental_start(messages, 2), 2)
        messages = [team('role_reply'), {'role': 'event', 'event_state': 'running'}, team('role_live')]
        self.assertEqual(transcripts._team_incremental_start(messages, 2), 0)

    def test_before_pages_are_contiguous_and_signed(self):
        messages = history(245)
        page = transcripts.transcript_before_page({'messages': messages}, 205, 40)
        self.assertEqual((page['start'], page['end']), (160, 205))
        self.assertTrue(page['page'])
        self.assertEqual(page['messages'], messages[160:205])
        self.assertEqual(page['next_anchor_sig'], transcripts.transcript_prefix_sig_v2(messages[205:208]))
        all_messages = list(messages[205:])
        before = 205
        while before:
            page = transcripts.transcript_before_page({'messages': messages}, before, 40)
            self.assertEqual(page['end'], before)
            before = page['start']
            all_messages = page['messages'] + all_messages
        self.assertEqual(all_messages, messages)
        for before, expected in ((999, 245), (-1, 0)):
            page = transcripts.transcript_before_page({'messages': messages}, before, 40)
            self.assertEqual(page['end'], expected)
        self.assertEqual(transcripts.transcript_before_page({'messages': []}, 0, 40)['messages'], [])

    def test_zero_window_has_legacy_prefix_signatures(self):
        messages = history(45)
        data = transcripts.transcript_window_since({'messages': messages}, 40)
        self.assertEqual(data['prefix_sig'], transcripts.transcript_prefix_sig(messages[:30]))
        self.assertEqual(data['prefix_sig_v2'], data['window_sig'])


class WindowRouteTests(unittest.TestCase):
    def request(self, query, *, cached=False, unlanded=False):
        raw = {'messages': history(245), 'revision': 7}
        server = SimpleNamespace(lock=threading.RLock(), sessions={SID: {'status': 'completed'}})
        url = '/api/sessions/' + SID + '/messages'
        handler = SimpleNamespace(server=server, path=url + '?' + urlencode(query, doseq=True),
                                  current_principal=lambda: SimpleNamespace(kind='owner'), send_json=Mock(),
                                  _session_followup_payload=lambda *a, **k: (None, [], False),
                                  _public_queued_messages=lambda *a: [])
        snapshot = {'message_count': 245, 'revision': 7, 'content_stamp': 'stamp', 'result': raw}
        with (patch.object(teams, 'has_team_history', return_value=False),
              patch.object(teams, 'resolve_single_model_target', return_value=None),
              patch.object(routes, 'content_stamp', return_value='stamp'),
              patch.object(routes, 'cached_transcript_snapshot', return_value=snapshot if cached else None),
              patch.object(routes, 'read_transcript', return_value=raw) as read,
              patch.object(routes, 'persisted_tail_snapshot', return_value=None),
              patch.object(routes.followup_outbox, 'has_unlanded', return_value=unlanded),
              patch.object(routes.goal_ledger, 'serialize_public_ledger', return_value=None)):
            routes.get_messages(handler, url, routes.MESSAGE_PATH_RE.fullmatch(url))
        status, result = handler.send_json.call_args.args
        return status, result, read.call_count

    def test_legacy_tail_exact_and_v3_aligned(self):
        for pv, expected in ((1, 205), (2, 205), (3, 200)):
            status, data, _ = self.request({'tail': 40, 'pv': pv})
            self.assertEqual(status, 200)
            self.assertEqual(data['start'], expected)
            self.assertEqual(data['messages'], history(245)[expected:])
            self.assertEqual(data.get('window_reset', False), pv == 3)

    def test_unchanged_cached_window_no_reread(self):
        query = {'since': 245, 'ws': 200, 'rev': 7, 'stamp': 'stamp', 'pv': 3}
        status, data, reads = self.request(query, cached=True)
        self.assertEqual(status, 200)
        self.assertEqual(reads, 0)
        self.assertTrue(data['unchanged'])
        self.assertEqual((data['window_start'], data['total']), (200, 245))
        self.assertTrue(data['has_more'])
        self.assertEqual(data['messages'], [])
        query.update(ws=250, max_delta=80, tail_fallback=40)
        _, data, reads = self.request(query, cached=True)
        self.assertEqual(reads, 1)
        self.assertTrue(data['window_reset'])

    def test_tail_and_page_reuse_valid_snapshot_without_outbox(self):
        for query in ({'tail': 40, 'pv': 3}, {'before': 200, 'limit': 40, 'pv': 3}):
            status, _, reads = self.request(query, cached=True)
            self.assertEqual(status, 200)
            self.assertEqual(reads, 0)
            _, _, reads = self.request(query, cached=True, unlanded=True)
            self.assertEqual(reads, 1)

    def test_route_reset_and_page(self):
        _, data, _ = self.request({'since': 20, 'ws': 0, 'max_delta': 80, 'tail_fallback': 40, 'pv': 3})
        self.assertTrue(data['window_reset'])
        self.assertEqual(data['start'], 200)
        _, data, _ = self.request({'before': 200, 'pv': 3})
        self.assertEqual((data['start'], data['end']), (160, 200))
        self.assertTrue(data['page'])

    def test_broker_owner_and_share_messages_use_bounded_route(self):
        from tatai.web import inprocess
        response = SimpleNamespace(status=200, body=b'{"messages": [], "total": 0}')
        scope = SimpleNamespace(session_id=SID, share_id_str='share-id')
        for topic, kwargs in ((f'session:{SID}:messages', {'device_id': b'device'}),
                              ('share:messages', {'share_scope': scope})):
            with self.subTest(topic=topic), patch.object(inprocess, 'dispatch_inprocess', return_value=response) as read:
                routes.broker_topic_snapshot(SimpleNamespace(), topic, 'connector', **kwargs)
                self.assertEqual(read.call_args.args[2], f'/api/sessions/{SID}/messages?tail=40&pv=3')

    def test_invalid_window_parameters(self):
        for key in ('ws', 'max_delta', 'tail_fallback', 'before', 'limit'):
            for value in ('', '-1', '1.5', 'abc', ['1', '2']):
                status, _, reads = self.request({key: value})
                self.assertEqual(status, 400, (key, value))
                self.assertEqual(reads, 0)
        for key in ('max_delta', 'tail_fallback', 'limit'):
            self.assertEqual(self.request({key: 0})[0], 400)


if __name__ == '__main__':
    unittest.main()
