"""Claude transcript parsing and desktop metadata: read only, host plumbing hidden."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import claude_sessions as cs

PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16
NATIVE = '0b1c2d3e-0000-4000-8000-000000000001'


def human(content, **extra):
    return {'type': 'user', 'origin': {'kind': 'human'}, 'message': {'role': 'user', 'content': content},
            'timestamp': '2026-11-10T00:00:00Z', **extra}


def assistant(blocks, mid='msg_1', usage=None, model='claude-opus-5-5'):
    message = {'role': 'assistant', 'id': mid, 'model': model, 'content': blocks}
    if usage:
        message['usage'] = usage
    return {'type': 'assistant', 'message': message, 'timestamp': '2026-11-10T00:00:01Z'}


class ParseLineTests(unittest.TestCase):
    def test_cli_leading_request_is_clean_and_survives_formatting(self):
        from tatai.hosts.claude.transcript import read_claude_transcript
        request_id = 'schedule_run_xxx'
        prompt = f'<session-board-request>{request_id}</session-board-request>\n继续检查任务'
        record = {'type': 'user', 'turnOrigin': 'sdk',
                  'message': {'role': 'user', 'content': prompt}}
        item = cs.parse_line(record)
        self.assertEqual(item['request_id'], request_id)
        self.assertEqual(item['text'], '继续检查任务')
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder) / (NATIVE + '.jsonl')
            transcript.write_text(json.dumps(record) + '\n')
            board = SimpleNamespace(lock=threading.RLock(), sessions={NATIVE: {
                'native_session_id': NATIVE, 'status': 'idle', 'cwd': folder,
            }}, claude_transcripts={NATIVE: transcript}, transcripts={})
            with patch('cli_continuations.get', return_value=None):
                message = read_claude_transcript(board, NATIVE)['messages'][0]
            self.assertEqual(message['request_id'], request_id)
            self.assertEqual(message['text'], '继续检查任务')

    def test_person_text_and_image_are_kept(self):
        image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'AAAA'}}
        item = cs.parse_line(human([image, {'type': 'text', 'text': ' 看看这个 '}]))
        self.assertEqual(item['role'], 'user')
        self.assertEqual(item['text'], '看看这个')
        self.assertEqual(item['images'], [(0, 'image/png')])
        self.assertFalse(item['board'])

    def test_host_plumbing_is_hidden(self):
        hidden = [
            {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'x'}]}},
            human('<task-notification>\n<task-id>a</task-id>'),
            {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': [{'type': 'text', 'text': '[Image: source: /tmp/x.png]'}]}},
            {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'text', 'text': '[Request interrupted by user]'}]}},
            human('子代理的话', isSidechain=True),
            assistant([{'type': 'thinking', 'thinking': '...'}]),
            assistant([{'type': 'tool_use', 'name': 'Bash', 'input': {}}]),
            {'type': 'attachment', 'attachment': {'type': 'environment'}},
        ]
        for record in hidden:
            self.assertIsNone(cs.parse_line(record), record)

    def test_compaction_summary_and_transcript_only_records_are_hidden(self):
        compaction_text = (
            'This session is being continued from a previous conversation that ran out of context. '
            'The summary below covers the earlier portion of the conversation.\n\n<system-reminder>summary</system-reminder>'
        )
        synthetic_records = [
            {
                'type': 'user',
                'isCompactSummary': True,
                'isVisibleInTranscriptOnly': True,
                'message': {'role': 'user', 'content': compaction_text},
                'timestamp': '2026-11-10T00:00:02Z',
            },
            human('Compaction with human origin', isCompactSummary=True),
            human('Visible only in transcript', isVisibleInTranscriptOnly=True),
            {
                'type': 'assistant',
                'isVisibleInTranscriptOnly': True,
                'message': {'role': 'assistant', 'id': 'msg_hidden', 'content': [{'type': 'text', 'text': 'internal'}]},
            },
            {
                'type': 'user',
                'message': {'role': 'user', 'content': compaction_text},
            },
            human([{'type': 'text', 'text': compaction_text}]),
        ]
        for record in synthetic_records:
            self.assertIsNone(cs.parse_line(record), record)
            self.assertFalse(cs._person_prompt(record), record)
        for record in synthetic_records[:3]:
            self.assertFalse(cs._human(record), record)

    def test_print_mode_prompt_without_origin_is_the_persons(self):
        record = {'type': 'user', 'turnOrigin': 'sdk', 'promptSource': 'sdk',
                  'message': {'role': 'user', 'content': '只回复 OK'}}
        self.assertEqual(cs.parse_line(record)['text'], '只回复 OK')
        channel = {'type': 'user', 'origin': {'kind': 'channel'}, 'message': {'role': 'user', 'content': '外部推送'}}
        self.assertIsNone(cs.parse_line(channel))

    def test_assistant_text_blocks_join(self):
        item = cs.parse_line(assistant([{'type': 'text', 'text': '甲'}, {'type': 'tool_use'}, {'type': 'text', 'text': '乙'}]))
        self.assertEqual((item['role'], item['text']), ('assistant', '甲\n\n乙'))

    def test_board_followup_from_stop_hook_is_a_board_user_message(self):
        record = {'type': 'user', 'isMeta': True,
                  'message': {'role': 'user', 'content': 'Stop hook feedback:\n【看板追问】\n请继续'}}
        item = cs.parse_line(record)
        self.assertEqual(item['text'], '请继续')
        self.assertTrue(item['board'])
        other = {'type': 'user', 'isMeta': True, 'message': {'role': 'user', 'content': 'Stop hook feedback:\n别的钩子'}}
        self.assertIsNone(cs.parse_line(other))

    def test_phases_preserve_empty_tool_only_contract(self):
        messages = [
            {'role': 'assistant', 'text': '', 'tool_only': True},
            {'role': 'assistant', 'text': 'Real reply', 'tool_only': True},
            {'role': 'assistant', 'text': 'Final reply', 'tool_only': False},
        ]
        for opened in (False, True):
            phased = cs.with_phases(messages, open_turn=opened)
            self.assertTrue(phased[0]['tool_only'])
            self.assertEqual(phased[0]['phase'], 'commentary')
            self.assertNotIn('tool_only', phased[1])
            self.assertNotIn('tool_only', phased[2])
            from tatai.hosts.claude.transcript import _compute_claude_phased
            computed, _, _ = _compute_claude_phased(messages, opened)
            self.assertTrue(computed[0]['tool_only'])
            self.assertEqual(computed[0]['phase'], 'commentary')
            self.assertNotIn('tool_only', computed[1])
            self.assertNotIn('tool_only', computed[2])

    def test_phases_mark_last_answer_before_next_prompt(self):
        messages = [{'role': 'user'}, {'role': 'assistant'}, {'role': 'assistant'}, {'role': 'user'}, {'role': 'assistant'}]
        phases = [m['phase'] for m in cs.with_phases(messages)]
        self.assertEqual(phases, [None, 'commentary', 'final_answer', None, 'final_answer'])

    def test_running_turn_has_no_final_answer_yet(self):
        messages = [{'role': 'user'}, {'role': 'assistant'}, {'role': 'user'}, {'role': 'assistant'}, {'role': 'assistant'}]
        phases = [m['phase'] for m in cs.with_phases(messages, open_turn=True)]
        self.assertEqual(phases, [None, 'final_answer', None, 'commentary', 'commentary'],
                         'earlier turns keep their final answer; the running one shows only progress')


class FileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / (NATIVE + '.jsonl')

    def write(self, *records, partial=''):
        with self.path.open('a', encoding='utf-8') as out:
            for record in records:
                out.write(json.dumps(record, ensure_ascii=False) + '\n')
            out.write(partial)

    def test_incremental_read_waits_for_complete_lines_and_reads_images_lazily(self):
        data = base64.b64encode(PNG).decode()
        image = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': data}}
        self.write(human([{'type': 'text', 'text': '第一问'}, image]), partial='{"type":"assist')
        messages, offset = cs.read_messages(self.path)
        self.assertEqual([m['text'] for m in messages], ['第一问'])
        self.assertEqual(cs.read_image(self.path, messages[0]['line'], 1), ('image/png', PNG))
        self.assertIsNone(cs.read_image(self.path, messages[0]['line'], 0))
        with self.path.open('a', encoding='utf-8') as out:
            out.write('ant","message":{"role":"assistant","content":[{"type":"text","text":"答"}]}}\n')
        more, offset = cs.read_messages(self.path, offset)
        self.assertEqual([m['text'] for m in more], ['答'])
        self.assertEqual(offset, self.path.stat().st_size)

    def test_turn_stats_count_each_request_once_since_last_prompt(self):
        usage = {'input_tokens': 1, 'cache_creation_input_tokens': 10, 'cache_read_input_tokens': 100, 'output_tokens': 5}
        tool_result = {'type': 'user', 'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'x'}]}}
        self.write(human('旧问题'), assistant([{'type': 'text', 'text': 'a'}], 'old', usage),
                   human('新问题'), tool_result,
                   assistant([{'type': 'thinking'}], 'm1', usage), assistant([{'type': 'text', 'text': 'b'}], 'm1', usage),
                   assistant([{'type': 'text', 'text': 'c'}], 'm2', usage, model='claude-sonnet-5-5'))
        self.assertEqual(cs.turn_stats(self.path), {'model': 'claude-sonnet-5-5', 'last_turn_tokens': 232})

    def test_mid_turn_compaction_preserves_commentary_phase_and_turn_stats(self):
        compaction_flagged = {
            'type': 'user',
            'isCompactSummary': True,
            'isVisibleInTranscriptOnly': True,
            'message': {
                'role': 'user',
                'content': (
                    'This session is being continued from a previous conversation that ran out of context. '
                    'The summary below covers the earlier portion of the conversation.\n\n'
                    + 'A' * 400
                ),
            },
            'timestamp': '2026-11-10T00:00:02Z',
        }
        compaction_prefix_only = {
            'type': 'user',
            'message': {
                'role': 'user',
                'content': 'This session is being continued from a previous conversation that ran out of context. Legacy summary.',
            },
            'timestamp': '2026-11-10T00:00:03Z',
        }
        pre_usage = {'input_tokens': 100, 'cache_read_input_tokens': 50, 'output_tokens': 20}
        post_usage = {'input_tokens': 30, 'cache_creation_input_tokens': 10, 'output_tokens': 40}
        self.write(
            human('审查亲友点菜功能的表现'),
            assistant([{'type': 'text', 'text': 'Building TestFlight 138.'}], 'm_pre', pre_usage, model='claude-opus-5-5'),
            compaction_flagged,
            compaction_prefix_only,
            assistant([{'type': 'text', 'text': 'TestFlight 138 上传完成，结论如下。'}], 'm_post', post_usage, model='claude-opus-5-5'),
        )
        messages, _ = cs.read_messages(self.path)
        self.assertEqual(
            [(m['role'], m['text']) for m in messages],
            [
                ('user', '审查亲友点菜功能的表现'),
                ('assistant', 'Building TestFlight 138.'),
                ('assistant', 'TestFlight 138 上传完成，结论如下。'),
            ],
        )
        phased = cs.with_phases(messages)
        self.assertEqual(
            [(m['role'], m['phase']) for m in phased],
            [('user', None), ('assistant', 'commentary'), ('assistant', 'final_answer')],
        )
        self.assertEqual(
            cs.turn_stats(self.path),
            {'model': 'claude-opus-5-5', 'last_turn_tokens': 250},
        )

    def test_turn_stats_report_the_effort_the_session_actually_ran_at(self):
        usage = {'input_tokens': 1, 'output_tokens': 1}
        first = assistant([{'type': 'text', 'text': 'a'}], 'm1', usage)
        first['effort'] = 'medium'
        bogus = assistant([{'type': 'text', 'text': 'b'}], 'm2', usage)
        bogus['effort'] = 'turbo'
        self.write(human('问题'), first, bogus)
        self.assertEqual(cs.turn_stats(self.path)['effort'], 'medium')

    def test_turn_stats_ignores_synthetic_model_after_real_model(self):
        usage = {'input_tokens': 10, 'output_tokens': 5}
        self.write(
            human('第一轮'),
            assistant([{'type': 'text', 'text': '正常回复'}], 'm1', usage, model='claude-fable-5-2'),
            human('第二轮'),
            assistant([{'type': 'text', 'text': "You've hit your 5-hour limit · resets 4:40am"}], 'm2', None, model='<synthetic>'),
        )
        stats = cs.turn_stats(self.path)
        self.assertEqual(stats.get('model'), 'claude-fable-5-2')

    def test_turn_stats_omits_model_when_transcript_only_has_synthetic(self):
        self.write(
            human('第一轮'),
            assistant([{'type': 'text', 'text': "You've hit your 5-hour limit"}], 'm1', None, model='<synthetic>'),
        )
        stats = cs.turn_stats(self.path)
        self.assertNotIn('model', stats)

    def test_clean_model_name_rejects_placeholders_and_keeps_real_models(self):
        for bad in (None, 123, '', '   ', '<synthetic>', ' <synthetic> ', '<unknown>', '<none>',
                    'synthetic', 'SYNTHETIC', 'unknown', 'None', 'null', 'N/A', 'undefined'):
            self.assertIsNone(cs.clean_model_name(bad), repr(bad))
        self.assertEqual(cs.clean_model_name(' claude-fable-5-2 '), 'claude-fable-5-2')
        self.assertEqual(cs.clean_model_name('fable'), 'fable')

    def test_find_transcript_only_matches_the_exact_session(self):
        projects = self.root / 'projects' / '-Users-x-proj'
        projects.mkdir(parents=True)
        target = projects / (NATIVE + '.jsonl')
        target.write_text('')
        original = cs.PROJECTS_DIR
        cs.PROJECTS_DIR = self.root / 'projects'
        cs._paths.clear()
        try:
            self.assertEqual(cs.find_transcript(NATIVE), target)
            self.assertIsNone(cs.find_transcript('../../etc/passwd'))
            self.assertIsNone(cs.find_transcript(NATIVE.replace('1', '2')))
        finally:
            cs.PROJECTS_DIR = original
            cs._paths.clear()

    def test_desktop_metadata_maps_cli_session_to_title_and_local_id(self):
        folder = self.root / 'acct' / 'org'
        folder.mkdir(parents=True)
        (folder / 'local_abc.json').write_text(json.dumps(
            {'sessionId': 'local_abc-1', 'cliSessionId': NATIVE, 'title': '  标题 ', 'isArchived': False}))
        (folder / 'local_bad.json').write_text('{not json')
        (folder / 'local_evil.json').write_text(json.dumps({'sessionId': 'local_x/../y', 'cliSessionId': 'nope'}))
        self.assertEqual(cs.desktop_metadata(self.root),
                         {NATIVE: {'desktop_local_id': 'local_abc-1', 'title': '标题', 'archived': False}})

    def test_desktop_metadata_reads_only_changed_files(self):
        folder = self.root / 'acct' / 'org'
        folder.mkdir(parents=True)
        for number in range(1, 201):
            native = f'0b1c2d3e-0000-4000-8000-{number:012x}'
            (folder / f'local_{number}.json').write_text(json.dumps({
                'cliSessionId': native, 'title': 'Original title',
            }))

        metadata, initial_revision = cs.desktop_metadata_with_revision(self.root)
        self.assertEqual(len(metadata), 200)
        metadata[NATIVE]['title'] = 'Caller mutation'
        target = folder / 'local_1.json'
        with patch.object(Path, 'open', autospec=True, side_effect=Path.open) as opened:
            metadata, revision = cs.desktop_metadata_with_revision(self.root)
            self.assertEqual(revision, initial_revision)
            self.assertEqual(metadata[NATIVE]['title'], 'Original title')
            self.assertEqual(opened.call_count, 0)

            # An absent root has its own revision and metadata.
            self.assertEqual(cs.desktop_metadata_with_revision(self.root / 'other'), ({}, 0))
            target.write_text(json.dumps({'cliSessionId': NATIVE, 'title': 'Updated'}))
            opened.reset_mock()
            metadata, changed_revision = cs.desktop_metadata_with_revision(self.root)
            self.assertGreater(changed_revision, revision)
            self.assertEqual(metadata[NATIVE]['title'], 'Updated')
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(opened.call_args.args[0], target)

            target.unlink()
            opened.reset_mock()
            metadata, deleted_revision = cs.desktop_metadata_with_revision(self.root)
            self.assertGreater(deleted_revision, changed_revision)
            self.assertNotIn(NATIVE, metadata)
            self.assertEqual(len(metadata), 199)
            self.assertEqual(opened.call_count, 0)


def wrap_up(**fields):
    return assistant([{'type': 'tool_use', 'id': 'toolu_w', 'name': cs.WRAP_UP_TOOL, 'input': fields}], mid='msg_w')


class NextStepTests(unittest.TestCase):
    def phases(self, *records):
        return cs.with_phases([m for m in map(cs.parse_line, records) if m])

    def test_box_sits_under_the_final_answer_and_is_answerable(self):
        out = self.phases(human('做吧'), assistant([{'type': 'text', 'text': '查看中'}], mid='a'),
                          wrap_up(recap='整理完了', ask='开始做吗？', actions=[{'label': '开始做'}, {'label': '先核实'}]),
                          assistant([{'type': 'text', 'text': '结论如下'}], mid='b'))
        self.assertEqual([m['phase'] for m in out], [None, 'commentary', 'final_answer'])
        self.assertEqual(out[-1]['next_step'], {'recap': '整理完了', 'ask': '开始做吗？', 'active': True,
                                                'actions': [{'label': '开始做'}, {'label': '先核实'}]})

    def test_answered_box_is_inactive(self):
        out = self.phases(wrap_up(recap='r', ask='推送吗？', actions=[{'label': '推送'}]),
                          assistant([{'type': 'text', 'text': '好了'}], mid='b'), human('推送'))
        self.assertFalse(out[0]['next_step']['active'])

    def test_recap_alone_draws_no_box(self):
        out = self.phases(wrap_up(recap='只有小结'), assistant([{'type': 'text', 'text': '好了'}], mid='b'))
        self.assertNotIn('next_step', out[0])

    def test_app_actions_are_labelled_and_buttons_capped(self):
        step = cs.next_step({'ask': '提交吗？', 'actions': [{'action': 'commit'}, {'action': 'rm -rf'}, {'label': ' 先不 '}, {'label': '多余'}]})
        self.assertEqual(step['actions'], [{'label': '提交', 'app_action': 'commit'}, {'label': '先不'}])

    def test_box_without_closing_text_stands_alone(self):
        out = self.phases(human('x'), wrap_up(ask='继续吗？', actions=[{'label': '继续'}]))
        self.assertEqual(out[-1]['text'], '')
        self.assertEqual(out[-1]['phase'], 'final_answer')
        self.assertTrue(out[-1]['next_step']['active'])


class PlanUsageTests(unittest.TestCase):
    def read(self, value):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'plan-usage-history.json'
            if value is not None:
                path.write_text(value if isinstance(value, str) else json.dumps(value))
            return cs.plan_usage(path)

    def test_latest_sample_becomes_remaining_percentages(self):
        usage = self.read({'version': 2, 'samples': [
            {'t': 1794408000000, 'org': 'o', 'u': {'fh': 50, 'sd': 10}},
            {'t': 1794408993645, 'org': 'o', 'u': {'fh': 0, 'sd': 3}}]})
        self.assertEqual(usage, {'windows': [{'windowDurationMins': 300, 'remainingPercent': 100},
                                             {'windowDurationMins': 10080, 'remainingPercent': 97}],
                                 'sampledAt': 1794408993.645})

    def test_missing_or_malformed_data_is_none(self):
        for value in (None, 'not json', {'samples': 'x'}, {'samples': [{'t': True, 'u': {'fh': 1}}, {'t': 1, 'u': {'fh': '5'}}]}):
            self.assertIsNone(self.read(value), value)

    def test_partial_and_out_of_range_values(self):
        usage = self.read({'samples': [{'t': 1000, 'u': {'sd': 130}}]})
        self.assertEqual(usage['windows'], [{'windowDurationMins': 10080, 'remainingPercent': 0}])


if __name__ == '__main__':
    unittest.main()
