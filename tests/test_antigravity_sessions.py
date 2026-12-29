"""Unit tests for Antigravity transcript parsing, media, token stats, and project discovery."""
import json
from pathlib import Path
import sys
import tempfile
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import antigravity_followups as agy_queue
import antigravity_hook_dispatch as agy_dispatch
import antigravity_sessions as agy_sessions
import cli_continuations
from tatai.core import team_orchestrator
from tatai.hosts.antigravity.transcript import _sync_antigravity_file_entry, read_antigravity_transcript
from tatai.hosts.antigravity.turns import _render_cli_handoff_messages

PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)


class AntigravitySessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.gemini = self.root / '.gemini'
        self.native = '8408254c-bee0-420c-8323-d7b86519c2af'
        self.logs = self.gemini / 'antigravity' / 'brain' / self.native / '.system_generated' / 'logs'
        self.logs.mkdir(parents=True)

    def write_jsonl(self, path, rows):
        path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')

    def test_tool_only_contract_survives_phases_and_host_reader(self):
        records = [
            {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'tool_calls': [{'name': 'run_command', 'args': {}}]},
            {'type': 'ERROR_MESSAGE', 'source': 'SYSTEM', 'content': 'Connection failed'},
        ]
        full = self.logs / 'transcript_full.jsonl'
        self.write_jsonl(full, records)
        raw, _ = agy_sessions.read_messages(full)
        self.assertEqual(len(raw), 2)
        for opened in (True, False):
            for message in agy_sessions.with_phases(raw, open_turn=opened):
                self.assertTrue(message['tool_only'])
                self.assertEqual(message['phase'], 'commentary')
        sid = self.native
        board = SimpleNamespace(lock=RLock(), sessions={sid: {'native_session_id': sid}}, transcripts={})
        with patch.object(agy_sessions, 'find_transcript', return_value=full), \
             patch('tatai.hosts.antigravity.transcript.cli_continuations.get', return_value=None):
            messages = read_antigravity_transcript(board, sid)['messages']
        self.assertEqual(len(messages), 2)
        for message in messages:
            self.assertTrue(message['tool_only'])
            self.assertEqual(message['phase'], 'commentary')

    def test_prefers_untruncated_full_transcript_and_extracts_messages_and_phases(self):
        media_file = self.gemini / 'antigravity' / 'brain' / self.native / 'shot.png'
        media_file.write_bytes(PNG_BYTES)
        compact = self.logs / 'transcript.jsonl'
        full = self.logs / 'transcript_full.jsonl'
        self.write_jsonl(compact, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-19T15:00:00Z',
             'content': '<USER_REQUEST>\n分析项目结构\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>',
             'truncated_fields': ['content']},
        ])
        board_sys = (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
            '<SYSTEM_MESSAGE>\n' + agy_queue.delivery_text('继续检查测试', 'req_12345678') + '\n</SYSTEM_MESSAGE>'
        )
        noise_sys = (
            'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
            '<SYSTEM_MESSAGE>\n[Message] background task finished\n</SYSTEM_MESSAGE>'
        )
        self.write_jsonl(full, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-19T15:00:00Z',
             'content': '<USER_REQUEST>\n分析项目完整结构与模块职责\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>',
             'media': [{'mime_type': 'image/png', 'uri': str(media_file)}]},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-19T15:00:02Z', 'input_tokens': 100, 'cache_read_tokens': 50, 'output_tokens': 20,
             'tool_calls': [{'name': 'run_command', 'args': {'toolSummary': '"Run unit tests"'}}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-19T15:00:05Z', 'input_tokens': 200, 'cache_read_tokens': 100, 'output_tokens': 80,
             'content': '这是第一轮完整结论。'},
            {'step_index': 3, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'created_at': '2026-11-19T15:00:06Z', 'content': noise_sys},
            {'step_index': 4, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE',
             'created_at': '2026-11-19T15:01:00Z', 'content': board_sys},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-19T15:01:05Z', 'input_tokens': 300, 'cache_read_tokens': 400, 'output_tokens': 50,
             'content': '测试已全部通过。'},
        ])

        chosen = agy_sessions.find_transcript(self.native, hint=str(compact), gemini_home=self.gemini)
        self.assertEqual(chosen, full)
        self.assertEqual(agy_sessions.first_title(chosen), '分析项目完整结构与模块职责')
        self.assertTrue(agy_sessions.receipt_matches(chosen, 'req_12345678'))
        self.assertFalse(agy_sessions.receipt_matches(chosen, 'req_other999'))

        raw_messages, _ = agy_sessions.read_messages(chosen)
        settled = agy_sessions.with_phases(raw_messages, open_turn=False)
        self.assertEqual([m['role'] for m in settled], ['user', 'assistant', 'assistant', 'user', 'assistant'])
        self.assertEqual(settled[0]['text'], '分析项目完整结构与模块职责')
        self.assertEqual(len(settled[0]['images']), 1)
        self.assertEqual(settled[1]['phase'], 'commentary')
        self.assertTrue(settled[1]['tool_only'])
        self.assertNotIn('tool_only', settled[2])
        self.assertIn('Run unit tests', settled[1]['text'])
        self.assertEqual(settled[2]['phase'], 'final_answer')
        self.assertEqual(settled[3]['text'], '继续检查测试')
        self.assertTrue(settled[3]['board'])
        self.assertEqual(settled[3]['request_id'], 'req_12345678')
        self.assertEqual(settled[4]['phase'], 'final_answer')

        running = agy_sessions.with_phases(raw_messages, open_turn=True)
        self.assertEqual(running[4]['phase'], 'commentary')

        stats = agy_sessions.turn_stats(chosen)
        self.assertEqual(stats, {'last_turn_tokens': 750})

        img = agy_sessions.read_image(str(media_file), 'image/png', gemini_home=self.gemini)
        self.assertEqual(img, ('image/png', PNG_BYTES))

        outside = self.root / 'outside.png'
        outside.write_bytes(PNG_BYTES)
        self.assertIsNone(agy_sessions.read_image(str(outside), 'image/png', gemini_home=self.gemini))

    def test_external_workflow_system_message_is_a_visible_turn_boundary(self):
        path = self.logs / 'transcript.jsonl'
        records = [
            ('SYSTEM_MESSAGE', 'SYSTEM', agy_queue.delivery_text('看板触发', 'req_12345678')),
            ('PLANNER_RESPONSE', 'MODEL', '上一轮答复'),
            ('SYSTEM_MESSAGE', 'SYSTEM', '无关系统消息'),
            ('SYSTEM_MESSAGE', 'SYSTEM',
             '<SYSTEM_MESSAGE>\n[Message] content=<larkai-antigravity-native request="node-1" nonce="00000000000000000000000000000000">\n'
             '核对接口设计\n保留段落\n</larkai-antigravity-native>\n</SYSTEM_MESSAGE>'),
            ('PLANNER_RESPONSE', 'MODEL', '本轮答复'),
        ]
        self.write_jsonl(path, [
            {'step_index': i, 'type': kind, 'source': source, 'content': content,
             'created_at': f'2026-11-19T15:00:0{i}Z'}
            for i, (kind, source, content) in enumerate(records)
        ])
        raw, _ = agy_sessions.read_messages(path)
        messages = agy_sessions.with_phases(raw, open_turn=False)
        self.assertEqual([msg['role'] for msg in messages], ['user', 'assistant', 'user', 'assistant'])
        self.assertEqual([msg['phase'] for msg in messages if msg['role'] == 'assistant'],
                         ['final_answer', 'final_answer'])
        self.assertEqual((messages[2]['text'], messages[2]['request_id']), ('核对接口设计\n保留段落', 'node-1'))
        self.assertTrue(messages[2]['workflow_trigger'])
        self.assertFalse(agy_sessions.active_turn_is_board_driven(path))
        self.assertFalse(agy_sessions.last_turn_is_board_followup(path))
        self.assertEqual(agy_sessions.extract_workflow_trigger(
            '<larkai-antigravity-native>无请求编号</larkai-antigravity-native>'),
            ('无请求编号', None))

    def test_tool_summary_deduplication_rich_tools_and_error_message_steps(self):
        path = self.logs / 'transcript_full.jsonl'
        self.write_jsonl(path, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-20T10:00:00Z', 'content': '<USER_REQUEST>\n检查并重构\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-20T10:00:02Z',
             'tool_calls': [
                 {'name': 'edit_file', 'args': {'Path': '"/a/b/BudgetViews.swift"'}},
                 {'name': 'edit_file', 'args': {'Path': '"/a/b/BudgetViews.swift"'}},
                 {'name': 'edit_file', 'args': {'Path': '"/a/b/BudgetViews.swift"'}},
                 {'name': 'invoke_subagent', 'args': {'TypeName': '"browser"', 'Role': '"UI Verifier"'}},
                 {'name': 'ask_question', 'args': {
                     'questions': json.dumps([{'question': '采用哪种路由方案？'}, {'question': '放行范围？'}], ensure_ascii=False)
                 }},
             ]},
            {'step_index': 2, 'source': 'SYSTEM', 'type': 'ERROR_MESSAGE',
             'created_at': '2026-11-20T10:00:05Z', 'error': 'API error (attempt 1): dial tcp timeout'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-20T10:00:10Z', 'content': '已完成全部重构。'},
        ])
        raw_messages, _ = agy_sessions.read_messages(path)
        settled = agy_sessions.with_phases(raw_messages, open_turn=False)
        self.assertEqual([m['phase'] for m in settled], [None, 'commentary', 'commentary', 'final_answer'])
        self.assertIn('调用 `edit_file`：BudgetViews.swift ×3', settled[1]['text'])
        self.assertIn('调用 `invoke_subagent`：browser · UI Verifier', settled[1]['text'])
        self.assertIn('调用 `ask_question`：采用哪种路由方案？（共 2 题）', settled[1]['text'])
        self.assertIn('系统重试/异常：API error (attempt 1)', settled[2]['text'])

    def test_stream_interruption_reassembles_cold_and_incremental_replies(self):
        path = self.logs / 'transcript_full.jsonl'
        reply = {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE'}
        retry = {'type': 'ERROR_MESSAGE', 'source': 'SYSTEM'}
        notice = 'The stream was interrupted. Please continue the task you were working on.'
        rows = [
            dict(reply, step_index=1, content='第一段'),
            dict(retry, step_index=2, error=notice),
            dict(reply, step_index=3, content='第二段', tool_calls=[]),
            dict(retry, step_index=4, content='Error: ' + notice.upper()),
            dict(reply, step_index=5, content='第三段'),
        ]
        sid = self.native
        board = SimpleNamespace(lock=RLock(), sessions={sid: {'native_session_id': sid}}, transcripts={})
        with (
            patch.object(agy_sessions, 'find_transcript', return_value=path),
            patch('tatai.hosts.antigravity.transcript.cli_continuations.get', return_value=None),
            patch.object(team_orchestrator, 'read_raw_host_transcript', read_antigravity_transcript),
        ):
            self.write_jsonl(path, rows[:1])
            read_antigravity_transcript(board, sid)
            for end in (2, 3, 4, 5):
                with self.subTest(end=end):
                    with path.open('a', encoding='utf-8') as stream:
                        stream.write(json.dumps(rows[end - 1], ensure_ascii=False) + '\n')
                    incremental = read_antigravity_transcript(board, sid)['messages']
                    raw, _ = agy_sessions.read_messages(path)
                    cold = agy_sessions.with_phases(raw)
                    expected_phases = ['final_answer', 'commentary'] * (end // 2)
                    if end % 2:
                        expected_phases.append('final_answer')
                    self.assertEqual([m['phase'] for m in cold], expected_phases)
                    self.assertEqual([m['phase'] for m in incremental], expected_phases)

                    complete = bool(end % 2)
                    expected = '\n\n'.join(row['content'] for row in rows[:end:2]) if complete else ''
                    self.assertEqual(team_orchestrator._extract_latest_assistant_reply(
                        board, sid, 0, flush_wait=0, final_only=True,
                    ), expected)
                    self.assertEqual(agy_sessions._transcript_tail_is_final_answer(path), complete)
                    self.assertEqual(agy_sessions.latest_final_answer_step(path),
                                     (end, expected) if complete else None)

    def test_cli_handoff_preserves_formal_reply_segments(self):
        path = self.logs / 'transcript_full.jsonl'
        reply = {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE'}
        self.write_jsonl(path, [
            dict(reply, content='断流前的正文'),
            {'type': 'ERROR_MESSAGE', 'source': 'SYSTEM',
             'error': 'The stream was interrupted. Please continue.'},
            dict(reply, content='续写的正文'),
        ])
        raw, _ = agy_sessions.read_messages(path)
        rendered = _render_cli_handoff_messages(raw)
        self.assertEqual([m['phase'] for m in rendered], ['final_answer', 'commentary', 'final_answer'])
        full, _ = cli_continuations.build_antigravity_handoff(
            self.native, cwd=str(self.root), root_transcript_path=path,
            root_messages=rendered, data_dir=self.root,
        )
        delta = cli_continuations.build_app_delta_handoff(rendered)
        for text, label in ((full, '助手回复'), (delta, '桌面端助手')):
            self.assertIn(f'【{label}】\n断流前的正文', text)
            self.assertIn(f'【{label}】\n续写的正文', text)
        self.assertNotIn('The stream was interrupted', delta)

    def test_stream_interruption_does_not_merge_across_meaningful_steps(self):
        path = self.logs / 'transcript_full.jsonl'
        reply = {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'status': 'DONE'}
        retry = {'type': 'ERROR_MESSAGE', 'source': 'SYSTEM',
                 'error': 'The stream was interrupted. Please continue.'}
        boundaries = (
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '新的问题'},
            {'type': 'GENERIC', 'source': 'MODEL', 'content': '工具结果'},
            dict(reply, content='工具旁白', tool_calls=[{'name': 'run_command'}]),
            {'type': 'ERROR_MESSAGE', 'source': 'SYSTEM', 'content': 'Network timeout. Please continue.'},
        )
        for boundary in boundaries:
            with self.subTest(boundary=boundary):
                self.write_jsonl(path, [
                    dict(reply, content='前文'), boundary, retry,
                    dict(reply, step_index=4, content='最终答复'),
                ])
                raw, _ = agy_sessions.read_messages(path)
                self.assertFalse(any(item.get('stream_continued') for item in raw))
                phased = agy_sessions.with_phases(raw)
                self.assertEqual(phased[-2]['phase'], 'commentary')
                if boundary.get('tool_calls'):
                    self.assertEqual(phased[-3]['phase'], 'commentary')
                self.assertEqual(agy_sessions.latest_final_answer_step(path), (4, '最终答复'))

    def test_subagent_detection_and_transcript_path_validation(self):
        sub_id = '11111111-2222-3333-4444-555555555555'
        sub_logs = self.gemini / 'antigravity-ide' / 'brain' / sub_id / '.system_generated' / 'logs'
        sub_logs.mkdir(parents=True)
        sub_file = sub_logs / 'transcript.jsonl'
        self.write_jsonl(sub_file, [
            {'step_index': 0, 'source': 'SYSTEM', 'type': 'USER_INPUT', 'content': 'Subagent prompt'},
        ])
        self.assertTrue(agy_sessions.is_subagent_transcript(sub_file))
        valid = agy_dispatch.transcript_path({'transcriptPath': str(sub_file)}, sub_id, gemini_home=self.gemini)
        self.assertEqual(valid, str(sub_file.resolve()))
        wrong_owner = agy_dispatch.transcript_path({'transcriptPath': str(sub_file)}, self.native, gemini_home=self.gemini)
        self.assertIsNone(wrong_owner)

    def test_known_projects_reads_folder_uris_and_skips_sidecars(self):
        proj_dir = self.gemini / 'config' / 'projects'
        proj_dir.mkdir(parents=True)
        repo = self.root / 'MyRepo'
        (repo / '.git').mkdir(parents=True)
        (proj_dir / '1.json').write_text(json.dumps({
            'id': 'p1', 'name': 'My Project',
            'projectResources': {'resources': [{'gitFolder': {'folderUri': repo.as_uri()}}]},
        }), encoding='utf-8')
        (proj_dir / 'sidecar.json').write_text(json.dumps({
            'id': 'p2', 'name': 'swarm/board', 'sidecar': {'sidecarId': 'swarm/board'},
            'projectResources': {'resources': [{'gitFolder': {'folderUri': repo.as_uri()}}]},
        }), encoding='utf-8')
        projects = agy_sessions.known_projects(proj_dir)
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]['name'], 'My Project')
        self.assertTrue(projects[0]['isGitRepository'])

    def test_discover_sessions_combines_summaries_db_and_brain_and_excludes_subagents(self):
        import sqlite3
        main_id = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
        sub_id = 'ffffffff-1111-4222-8333-444444444444'
        repo = self.root / 'SessionBoardRepo'
        repo.mkdir()
        # Write transcript for main_id in antigravity-ide and older CLI summary with step_index=-1
        logs = self.gemini / 'antigravity-ide' / 'brain' / main_id / '.system_generated' / 'logs'
        logs.mkdir(parents=True)
        self.write_jsonl(logs / 'transcript.jsonl', [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-18T15:36:31Z', 'content': '<USER_REQUEST>\n原始提问标题\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-18T15:37:00Z', 'content': '已完成分析。',
             'input_tokens': 300, 'cache_read_tokens': 100, 'output_tokens': 50},
        ])
        for app, status, mod_time, step_idx, ws in (
            ('antigravity-cli', '', '2026-11-18 16:00:00+00:00', -1, ''),
            ('antigravity', 'CASCADE_RUN_STATUS_IDLE', '2026-11-18 16:36:17+00:00', 12, json.dumps([repo.as_uri()])),
        ):
            app_dir = self.gemini / app
            app_dir.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(app_dir / 'conversation_summaries.db')
            con.execute('''CREATE TABLE conversation_summaries (
                conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
                last_modified_time TEXT, workspace_uris TEXT, status TEXT,
                agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
                not_fully_idle INT, killed INT, last_user_input_time TEXT,
                last_user_input_step_index INT)''')
            con.execute('CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL)')
            con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                main_id, 'AI 总结标题', '预览', 20, mod_time, ws, status, '', '', 0, 0, 0,
                '2026-11-18 16:29:13+00:00', step_idx,
            ))
            con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
                sub_id, '', '', 5, mod_time, ws, 'CASCADE_RUN_STATUS_IDLE', 'browser', main_id, 1, 0, 0,
                '0001-01-01 00:00:00+00:00', -1,
            ))
            con.commit()
            con.close()

        sessions, subagents = agy_sessions.discover_sessions(gemini_home=self.gemini)
        self.assertIn(sub_id, subagents)
        self.assertNotIn(main_id, subagents)
        by_id = {item['native_session_id']: item for item in sessions}
        self.assertIn(main_id, by_id)
        self.assertNotIn(sub_id, by_id)
        found = by_id[main_id]
        self.assertEqual(found['title'], 'AI 总结标题')
        self.assertEqual(found['cwd'], str(repo.resolve()))
        self.assertTrue(found['idle'])
        self.assertFalse(found['running'])
        self.assertEqual(found['last_turn_tokens'], 450)

    def test_multi_day_cron_wakeups_preserve_final_answers_and_ignore_short_timers(self):
        path = self.logs / 'transcript_full.jsonl'
        cid = self.native
        rows = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-25T07:00:00Z',
             'content': '<USER_REQUEST>\n每日巡检\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-25T07:01:00Z',
             'tool_calls': [{'name': 'schedule', 'args': {
                 'CronExpression': '30 23 * * *', 'IsDaemon': True, 'Prompt': '每日巡检',
             }}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-11-25T07:01:02Z',
             'content': f'Tool is running as a background task with task id: {cid}/task-860\nTask Description: Cron: 30 23 * * *, Prompt: 每日巡检'},
            {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-25T07:10:00Z',
             'content': 'Day 1 最终日报。'},
            # Day 2 cron wakeup
            {'step_index': 4, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-26T07:30:22Z',
             'content': (
                 'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
                 '<SYSTEM_MESSAGE>\n'
                 f'[Message] timestamp=2026-11-26T07:30:22Z sender={cid}/task-860 '
                 'priority=MESSAGE_PRIORITY_HIGH content=【每日巡检】\n'
                 '</SYSTEM_MESSAGE>'
             )},
            {'step_index': 5, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:31:00Z',
             'tool_calls': [{'name': 'schedule', 'args': {
                 'DurationSeconds': 60, 'Prompt': 'Subagent check', 'TimerCondition': 'any',
             }}]},
            {'step_index': 6, 'source': 'MODEL', 'type': 'GENERIC', 'status': 'RUNNING',
             'created_at': '2026-11-26T07:31:01Z',
             'content': f'Tool is running as a background task with task id: {cid}/task-900\nTask Description: Timer: 1m, Prompt: Subagent check'},
            {'step_index': 7, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:31:05Z',
             'content': '正在并行采集中，稍候汇报。'},
            # Short 60s timer (< 300s, non-daemon) fires mid-turn -> must NOT promote step 7!
            {'step_index': 8, 'source': 'SYSTEM', 'type': 'SYSTEM_MESSAGE', 'status': 'DONE',
             'created_at': '2026-11-26T07:32:05Z',
             'content': (
                 'The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
                 '<SYSTEM_MESSAGE>\n'
                 f'[Message] timestamp=2026-11-26T07:32:05Z sender={cid}/task-900 '
                 'priority=MESSAGE_PRIORITY_HIGH content=Subagent check\n'
                 '</SYSTEM_MESSAGE>'
             )},
            {'step_index': 9, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:33:00Z',
             'tool_calls': [{'name': 'run_command', 'args': {'toolSummary': '"Write Feishu report"'}}]},
            {'step_index': 10, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
             'created_at': '2026-11-26T07:35:00Z',
             'content': 'Day 2 最终日报。'},
        ]

        # 1. Cold read (offset=0) while Day 2 is running (up to step 9)
        self.write_jsonl(path, rows[:10])
        raw_running, _ = agy_sessions.read_messages(path)
        phased_running = agy_sessions.with_phases(raw_running, open_turn=True)
        self.assertEqual(
            [m['phase'] for m in phased_running],
            [None, 'commentary', 'final_answer', 'commentary', 'commentary', 'commentary'],
        )
        self.assertEqual(phased_running[2]['text'], 'Day 1 最终日报。')
        self.assertTrue(all('turn_end' not in m for m in phased_running))

        # 2. Cold read (offset=0) once Day 2 completes
        self.write_jsonl(path, rows)
        raw_done, _ = agy_sessions.read_messages(path)
        phased_done = agy_sessions.with_phases(raw_done, open_turn=False)
        self.assertEqual(
            [m['phase'] for m in phased_done],
            [None, 'commentary', 'final_answer', 'commentary', 'commentary', 'commentary', 'final_answer'],
        )
        self.assertEqual(phased_done[2]['text'], 'Day 1 最终日报。')
        self.assertEqual(phased_done[4]['text'], '正在并行采集中，稍候汇报。')
        self.assertEqual(phased_done[6]['text'], 'Day 2 最终日报。')
        self.assertTrue(raw_done[2]['turn_end'])
        self.assertTrue(all(not m.get('scheduled_turn') for m in raw_done[:3]))
        self.assertTrue(all(m['role'] == 'assistant' and m['scheduled_turn'] for m in raw_done[3:]))
        self.assertTrue(all('turn_end' not in m for m in phased_done))

        # 3. Incremental chunked reads with state dict (chunk boundary right before cron wakeup)
        state = {'items': []}
        self.write_jsonl(path, rows[:4])
        chunk1, off = agy_sessions.read_messages(path, 0, state=state)
        state['items'].extend(chunk1)
        self.write_jsonl(path, rows[:5])
        chunk2, off = agy_sessions.read_messages(path, off, state=state)
        state['items'].extend(chunk2)
        self.assertEqual(chunk2, [])
        self.assertTrue(state['items'][-1].get('turn_end'))
        self.assertTrue(state['in_scheduled_turn'])
        self.write_jsonl(path, rows)
        chunk3, off = agy_sessions.read_messages(path, off, state=state)
        state['items'].extend(chunk3)
        phased_inc = agy_sessions.with_phases(state['items'], open_turn=False)
        self.assertEqual(phased_inc, phased_done)

    def test_idle_restart_wakeup_ends_previous_reply_without_adding_user_message(self):
        path = self.logs / 'transcript_full.jsonl'
        prior = {'type': 'PLANNER_RESPONSE', 'source': 'MODEL', 'content': '前一轮答复'}
        notice = {
            'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM',
            'content': (
                '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-10T02:35:36Z sender=system '
                'priority=MESSAGE_PRIORITY_NORMAL content=[Notice] All your background tasks '
                'have been stopped due to server restart. Interrupted schedules may be recreated.\n'
                '</SYSTEM_MESSAGE>'
            ),
        }
        recovery = dict(prior, content='已恢复定时任务')
        active_tool = dict(prior, content='', tool_calls=[{'name': 'run_command'}])
        for steps, scheduled in (
            ([prior, notice], True),
            ([prior, active_tool, notice], False),
            ([prior, dict(notice, source='SYSTEM_SDK')], False),
        ):
            with self.subTest(steps=steps):
                self.write_jsonl(path, steps + [recovery])
                raw, _ = agy_sessions.read_messages(path)
                self.assertTrue(all(m['role'] == 'assistant' for m in raw))
                self.assertEqual(bool(raw[0].get('turn_end')), scheduled)
                self.assertEqual(bool(raw[-1].get('scheduled_turn')), scheduled)
                self.assertEqual(
                    agy_sessions.with_phases(raw)[0]['phase'],
                    'final_answer' if scheduled else 'commentary',
                )

        for prompt in (
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'content': '桌面追问'},
            {'type': 'SYSTEM_MESSAGE', 'source': 'SYSTEM_SDK',
             'content': agy_queue.delivery_text('看板追问', 'req_12345678')},
        ):
            with self.subTest(prompt=prompt):
                self.write_jsonl(path, [prior, notice, recovery, prompt, prior])
                raw, _ = agy_sessions.read_messages(path)
                self.assertEqual([m['role'] for m in raw], ['assistant', 'assistant', 'user', 'assistant'])
                self.assertTrue(raw[1]['scheduled_turn'])
                self.assertNotIn('scheduled_turn', raw[-1])

        self.write_jsonl(path, [prior, notice, recovery])
        state = {}
        _, offset = agy_sessions.read_messages(path, state=state)
        self.assertTrue(state['in_scheduled_turn'])
        self.write_jsonl(path, [prior])
        raw, _ = agy_sessions.read_messages(path, offset, state=state)
        self.assertFalse(state['in_scheduled_turn'])
        self.assertNotIn('scheduled_turn', raw[0])

        self.write_jsonl(path, [prior, notice, recovery])
        board = SimpleNamespace()
        entry = _sync_antigravity_file_entry(board, self.native, path)
        self.assertTrue(entry['in_scheduled_turn'])
        replacement = path.with_suffix('.new')
        self.write_jsonl(replacement, [dict(prior, content='新日志' * entry['offset'])])
        replacement.replace(path)
        entry = _sync_antigravity_file_entry(board, self.native, path)
        self.assertFalse(entry['in_scheduled_turn'])
        self.assertEqual(len(entry['items']), 1)
        self.assertNotIn('scheduled_turn', entry['items'][0])

    def test_read_image_sniffs_real_mime_when_transcript_declares_png_for_jpeg(self):
        cid = '71797210-2b7a-5ef4-8f12-3f1c55237d28'
        brain = self.root / 'antigravity' / 'brain' / cid
        uploaded = brain / '.user_uploaded'
        uploaded.mkdir(parents=True, exist_ok=True)
        jpeg_bytes = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'
        jpg_path = uploaded / 'desktop_shot.jpg'
        jpg_path.write_bytes(jpeg_bytes)
        bad_path = uploaded / 'not_an_image.jpg'
        bad_path.write_bytes(b'plain text payload')

        transcript = brain / '.system_generated' / 'logs' / 'transcript.jsonl'
        transcript.parent.mkdir(parents=True, exist_ok=True)
        self.write_jsonl(transcript, [
            {
                'step_index': 0,
                'source': 'USER_EXPLICIT',
                'type': 'USER_INPUT',
                'created_at': '2026-11-29T01:00:00Z',
                'content': '<USER_REQUEST>\n看下这两张图\n</USER_REQUEST>',
                'media': [
                    {'uri': jpg_path.as_uri(), 'mime_type': 'image/png'},
                    {'uri': bad_path.as_uri(), 'mime_type': 'image/png'},
                ],
            },
        ])

        msgs, _ = agy_sessions.read_messages(transcript)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(len(msgs[0]['images']), 2)

        res = agy_sessions.read_image(jpg_path.as_uri(), 'image/png', gemini_home=self.root)
        self.assertEqual(res, ('image/jpeg', jpeg_bytes))
        self.assertIsNone(agy_sessions.read_image(bad_path.as_uri(), 'image/png', gemini_home=self.root))


if __name__ == '__main__':
    unittest.main()
