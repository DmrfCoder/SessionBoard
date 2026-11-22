"""Captured official hook wrapper shapes with synthetic board text."""
from pathlib import Path
import json
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_sessions as sessions
from claude_followups import delivery_text

# Wrapper structure captured from an official asyncRewake host artifact.
# The marker and follow-up content are synthetic fixtures, not a Desktop run.
CAPTURED_STOP_WRAPPER = (
    '<task-notification>\n'
    '<summary>Stop hook feedback</summary>\n'
    '</task-notification>\n'
    '<system-reminder>\n'
    'Stop hook blocking error from command "Stop": 【看板追问】\n'
    '继续核对\n\n'
    '</system-reminder>'
)
TRUSTED_ORIGIN = {'kind': 'task-notification', 'producer': 'session-task'}
ENVELOPED_STOP_WRAPPER = CAPTURED_STOP_WRAPPER.replace(
    '【看板追问】\n', '【看板追问】\n<session-board-request>req-00000001</session-board-request>\n')
# The Desktop App emits a single newline before the closing reminder tag.
DESKTOP_STOP_WRAPPER = ENVELOPED_STOP_WRAPPER.replace(
    '继续核对\n\n</system-reminder>', '继续核对\n\n保留第二段\n</system-reminder>')
# The Desktop App keeps the Stop feedback label when a SessionStart hook wakes a reopened session.
DESKTOP_RESUME_WRAPPER = DESKTOP_STOP_WRAPPER.replace('command "Stop"', 'command "SessionStart:resume"')


def notification(content=CAPTURED_STOP_WRAPPER, **fields):
    return {'type': 'user', 'origin': dict(TRUSTED_ORIGIN),
            'message': {'role': 'user', 'content': content}, 'timestamp': '2026-11-11T01:00:00Z', **fields}


class RewakeMessageTests(unittest.TestCase):
    def test_captured_official_wrapper_becomes_a_board_user_message(self):
        item = sessions.parse_line(notification())
        self.assertEqual(item, {'role': 'user', 'text': '继续核对', 'board': True, 'images': [],
                                'timestamp': '2026-11-11T01:00:00Z', 'message_id': None})

    def test_captured_wrapper_also_works_in_a_text_content_block(self):
        item = sessions.parse_line(notification([{'type': 'text', 'text': CAPTURED_STOP_WRAPPER}]))
        self.assertIsNotNone(item)
        self.assertEqual((item['text'], item['board'], item['images']), ('继续核对', True, []))

    def test_enveloped_followup_carries_the_board_request_id(self):
        item = sessions.parse_line(notification(ENVELOPED_STOP_WRAPPER))
        self.assertEqual((item['text'], item['request_id']), ('继续核对', 'req-00000001'))
        self.assertNotIn('request_id', sessions.parse_line(notification()))

    def test_delivered_interaction_guidance_is_hidden_from_the_displayed_user_message(self):
        prompt = '执行测试操作\n请保留第二段'
        reason = delivery_text(prompt, 'req-00000001')
        self.assertIn('AskUserQuestion', reason)
        content = CAPTURED_STOP_WRAPPER.replace('【看板追问】\n继续核对', reason)
        item = sessions.parse_line(notification(content))
        self.assertEqual((item['text'], item['request_id']), (prompt, 'req-00000001'))

    def test_desktop_wrapper_preserves_the_prompt_paragraphs(self):
        sources = [DESKTOP_RESUME_WRAPPER.replace('SessionStart:resume', 'SessionStart:' + source)
                   for source in ('startup', 'clear', 'compact')]
        for content in (DESKTOP_STOP_WRAPPER, DESKTOP_RESUME_WRAPPER, *sources):
            with self.subTest(content=content):
                item = sessions.parse_line(notification(content, turnOrigin='task_notification'))
                self.assertIsNotNone(item)
                self.assertEqual((item['text'], item['board']), ('继续核对\n\n保留第二段', True))

    def test_analogous_session_start_wrapper_requires_matching_event_names(self):
        # Synthetic analogue; only the Stop wrapper above was captured.
        content = CAPTURED_STOP_WRAPPER.replace('Stop', 'SessionStart')
        item = sessions.parse_line(notification(content))
        self.assertIsNotNone(item)
        self.assertEqual((item['text'], item['board']), ('继续核对', True))

    def test_multiline_board_content_keeps_its_text_and_removes_only_host_plumbing(self):
        content = CAPTURED_STOP_WRAPPER.replace('继续核对', '继续核对\n\n保留第二段\n<example>原样保留</example>')
        item = sessions.parse_line(notification(content))
        self.assertIsNotNone(item)
        self.assertEqual(item['text'], '继续核对\n\n保留第二段\n<example>原样保留</example>')

    def test_only_the_exact_host_origin_can_unwrap_an_async_notification(self):
        origins = [None, {}, {'kind': 'human'}, {'kind': 'channel'},
                   {'kind': 'task-notification'}, {'kind': 'task-notification', 'producer': 'other'},
                   {'kind': 'channel', 'producer': 'session-task'}]
        for origin in origins:
            with self.subTest(origin=origin):
                self.assertIsNone(sessions.parse_line(notification(origin=origin)))

    def test_unrelated_or_malformed_host_notifications_stay_hidden(self):
        contents = [
            CAPTURED_STOP_WRAPPER.replace('<summary>Stop hook feedback</summary>', '<summary>Other task</summary>'),
            CAPTURED_STOP_WRAPPER.replace('command "Stop"', 'command "Other"'),
            DESKTOP_RESUME_WRAPPER.replace('SessionStart:resume', 'SessionStart:other'),
            DESKTOP_RESUME_WRAPPER.replace('SessionStart:resume', 'PreToolUse'),
            DESKTOP_RESUME_WRAPPER.replace('Stop hook', 'SessionStart hook'),
            CAPTURED_STOP_WRAPPER.replace('Stop hook blocking', 'SessionStart hook blocking'),
            CAPTURED_STOP_WRAPPER.replace('【看板追问】', 'diagnostic before 【看板追问】'),
            CAPTURED_STOP_WRAPPER.replace('<system-reminder>\n', ''),
            CAPTURED_STOP_WRAPPER.replace('\n\n</system-reminder>', '</system-reminder>'),
            CAPTURED_STOP_WRAPPER + '\nextra host text',
            'extra host text\n' + CAPTURED_STOP_WRAPPER,
            '【看板追问】\n没有可信包装',
            '<task-notification>\n<summary>Other task</summary>\n【看板追问】\n继续核对\n</task-notification>',
        ]
        for content in contents:
            with self.subTest(content=content):
                self.assertIsNone(sessions.parse_line(notification(content)))

    def test_human_marker_text_remains_an_ordinary_human_message(self):
        for content in ['【看板追问】\n手写标记', 'Stop hook feedback:\n【看板追问】\n手写反馈']:
            with self.subTest(content=content):
                item = sessions.parse_line(notification(content, origin={'kind': 'human'}))
                self.assertEqual((item['text'], item['board']), (content, False))
        self.assertIsNone(sessions.parse_line(notification(origin={'kind': 'human'})))

    def test_legacy_meta_followups_still_use_the_original_stop_feedback_format(self):
        for content in ['Stop hook feedback:\n【看板追问】\n旧追问', '【看板追问】\n旧追问']:
            with self.subTest(content=content):
                record = {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': content}}
                item = sessions.parse_line(record)
                self.assertEqual((item['text'], item['board']), ('旧追问', True))

    def test_sidechain_async_followups_remain_hidden(self):
        self.assertIsNone(sessions.parse_line(notification(isSidechain=True)))


class RewakeReceiptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'transcript.jsonl'

    def write(self, *records, tail=''):
        self.path.write_text(''.join(json.dumps(record, ensure_ascii=False) + '\n' for record in records) + tail)

    def matches(self, prompt_id='prompt-new', request_id='req-00000001'):
        return sessions.rewake_receipt_matches(self.path, prompt_id, request_id)

    def test_envelope_is_stripped_from_visible_board_text(self):
        item = sessions.parse_line(notification(ENVELOPED_STOP_WRAPPER))
        self.assertEqual((item['text'], item['board']), ('继续核对', True))
        legacy = {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content':
                  'Stop hook feedback:\n【看板追问】\n<session-board-request>req-00000001</session-board-request>\n旧追问'}}
        item = sessions.parse_line(legacy)
        self.assertEqual((item['text'], item['board']), ('旧追问', True))

    def test_only_an_exact_optional_envelope_line_is_removed(self):
        for envelope in ['<session-board-request>short</session-board-request>',
                         '<session-board-request>req-00000001</session-board-request> extra',
                         ' <session-board-request>req-00000001</session-board-request>']:
            with self.subTest(envelope=envelope):
                content = CAPTURED_STOP_WRAPPER.replace('继续核对', envelope + '\n继续核对')
                self.assertEqual(sessions.parse_line(notification(content))['text'], envelope + '\n继续核对')

    def test_exact_trusted_wrapper_prompt_id_and_request_id_prove_the_receipt(self):
        self.write(notification(ENVELOPED_STOP_WRAPPER, promptId='prompt-new'))
        self.assertTrue(self.matches())
        self.assertFalse(self.matches(prompt_id='prompt-old'))
        self.assertFalse(self.matches(request_id='req-00000002'))

    def test_desktop_wrapper_requires_matching_prompt_and_request_ids(self):
        sources = [DESKTOP_RESUME_WRAPPER.replace('SessionStart:resume', 'SessionStart:' + source)
                   for source in ('startup', 'clear', 'compact')]
        for content in (DESKTOP_STOP_WRAPPER, DESKTOP_RESUME_WRAPPER, *sources):
            with self.subTest(content=content):
                self.write(notification(content, turnOrigin='task_notification', promptId='prompt-new'))
                self.assertTrue(self.matches())
                self.assertFalse(self.matches(prompt_id='prompt-old'))
                self.assertFalse(self.matches(request_id='req-00000002'))

    def test_receipt_accepts_content_blocks_and_session_start_analogue(self):
        content = ENVELOPED_STOP_WRAPPER.replace('Stop', 'SessionStart')
        self.write(notification([{'type': 'text', 'text': content}], promptId='prompt-new'))
        self.assertTrue(self.matches())

    def test_receipt_accepts_existing_uuid_and_confirmation_request_id_formats(self):
        for request_id in ['12345678-0000-4000-8000-000000000001', 'confirm_abcdef0123456789']:
            with self.subTest(request_id=request_id):
                content = ENVELOPED_STOP_WRAPPER.replace('req-00000001', request_id)
                self.write(notification(content, promptId='prompt-new'))
                self.assertTrue(self.matches(request_id=request_id))

    def test_untrusted_origins_sidechains_and_other_record_types_cannot_prove_receipts(self):
        fields = [{'origin': None}, {'origin': {'kind': 'human'}}, {'origin': {'kind': 'channel'}},
                  {'origin': {'kind': 'task-notification', 'producer': 'other'}},
                  {'isSidechain': True}, {'type': 'assistant'}]
        for extra in fields:
            with self.subTest(extra=extra):
                self.write(notification(ENVELOPED_STOP_WRAPPER, promptId='prompt-new', **extra))
                self.assertFalse(self.matches())

    def test_legacy_unwrapped_and_malformed_envelopes_are_not_receipts(self):
        contents = [CAPTURED_STOP_WRAPPER,
                    ENVELOPED_STOP_WRAPPER.replace('command "Stop"', 'command "Other"'),
                    ENVELOPED_STOP_WRAPPER.replace('【看板追问】\n', '【看板追问】\n\n'),
                    'Stop hook feedback:\n【看板追问】\n<session-board-request>req-00000001</session-board-request>\n继续核对',
                    ENVELOPED_STOP_WRAPPER.replace('继续核对', '')]
        for content in contents:
            with self.subTest(content=content):
                self.write(notification(content, promptId='prompt-new', isMeta=True))
                self.assertFalse(self.matches())

    def test_missing_ids_files_and_incomplete_records_fail_closed(self):
        self.assertFalse(self.matches())
        record = notification(ENVELOPED_STOP_WRAPPER, promptId='prompt-new')
        self.write(record)
        for prompt_id, request_id in [(None, 'req-00000001'), ('', 'req-00000001'),
                                      ('prompt-new', None), ('prompt-new', ''), ('prompt-new', 'short')]:
            with self.subTest(prompt_id=prompt_id, request_id=request_id):
                self.assertFalse(self.matches(prompt_id=prompt_id, request_id=request_id))
        self.write(notification(ENVELOPED_STOP_WRAPPER))
        self.assertFalse(self.matches())
        self.write(tail=json.dumps(record))  # no JSONL terminator: the host may still be writing
        self.assertFalse(self.matches())
        self.write(tail=json.dumps(record)[:-20])
        self.assertFalse(self.matches())

    def test_complete_receipt_before_an_incomplete_tail_still_proves_delivery(self):
        self.write(notification(ENVELOPED_STOP_WRAPPER, promptId='prompt-new'), tail='{"type":"assistant"')
        self.assertTrue(self.matches())


if __name__ == '__main__':
    unittest.main()
