"""Claude transcript parsing and desktop metadata: read only, host plumbing hidden."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest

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

    def test_phases_mark_last_answer_before_next_prompt(self):
        messages = [{'role': 'user'}, {'role': 'assistant'}, {'role': 'assistant'}, {'role': 'user'}, {'role': 'assistant'}]
        phases = [m['phase'] for m in cs.with_phases(messages)]
        self.assertEqual(phases, [None, 'commentary', 'final_answer', None, 'final_answer'])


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


if __name__ == '__main__':
    unittest.main()
