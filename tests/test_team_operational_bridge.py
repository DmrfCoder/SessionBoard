import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_team_archive_policy as archive_tests
from tatai.core import archive_bridge, team_orchestrator, teams
from tatai.core.transcripts import read_transcript


NOTE_ROUTE = '/api/sessions/runbook-notes'
SUMMARY_ROUTE = '/api/sessions/delegation-summary'
NOTE = '- 名称：核验运行态\n- 命令/入口：verify --running\n- 关键参数与前提：进入项目目录'
OTHER_NOTE = '- 名称：定位请求\n- 命令/入口：inspect --request ID'


def note_block(note):
    return f'<tower-runbook-note>\n{note}\n</tower-runbook-note>'


class RunbookNotesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.extensions = self.root / 'extensions'
        env = patch.dict(os.environ, {'TOWER_HOOK_EXTENSIONS_DIR': str(self.extensions),
                                      'LARKAI_BRIDGE_DISABLED': '0'})
        env.start()
        self.addCleanup(env.stop)

    def test_archive_operations_use_first_capable_extension_and_legacy_when_registry_is_empty(self):
        def respond(path, body, headers):
            if body.get('turn_id') == 'too-big':
                return 200, b' ' * (1024 * 1024) + b'{}'
            if body.get('turn_id') == 'unavailable':
                return 503, {'error': 'unavailable'}
            return 200, {'ok': True}

        selected = archive_tests._MockLarkAIServer('selected-token', respond)
        self.addCleanup(selected.close)
        legacy = archive_tests._MockLarkAIServer('legacy-token')
        self.addCleanup(legacy.close)
        legacy_token = self.root / 'token'
        legacy_token.write_text(legacy.expected_token, encoding='utf-8')
        selected_token = self.root / 'selected-token'
        selected_token.write_text('expired-token', encoding='utf-8')
        hook_only = archive_tests._write_extension(self.extensions, 'hook-only', legacy.url, legacy_token, priority=1)
        first = archive_tests._write_extension(
            self.extensions, 'archive-first', selected.url, selected_token, priority=20,
            capabilities=['archive_bridge'], archive_bridge_paths={
                'delegation': '/custom/delegate', 'runbook_notes': '/custom/notes',
                'delegation_summary': '/custom/summary',
            },
        )
        second = archive_tests._write_extension(self.extensions, 'archive-second', legacy.url, legacy_token,
                                                priority=30, capabilities=['hook_policy', 'archive_bridge'])
        with patch.dict(os.environ, {'LARKAI_BACKEND_URL': legacy.url, 'LARKAI_DATA_DIR': str(self.root)}):
            self.assertIsNone(archive_bridge.notify_turn_runbook_notes('root', turn_id='expired', notes=[NOTE]))
            selected_token.write_text(selected.expected_token, encoding='utf-8')
            self.assertEqual(archive_bridge.notify_worker_delegation(
                'worker', root_session_id='root', role_spec={'id': 'review'}, archive_mode='read_only',
            ), {'ok': True})
            self.assertEqual(archive_bridge.notify_turn_runbook_notes('root', turn_id='turn', notes=[NOTE]), {'ok': True})
            self.assertEqual(archive_bridge.notify_pipeline_summary(
                'root', turn_id='turn', prompt='P', answer='A',
            ), {'ok': True})
            for turn_id in ('too-big', 'unavailable'):
                self.assertIsNone(archive_bridge.notify_turn_runbook_notes('root', turn_id=turn_id, notes=[NOTE]))
            self.assertEqual(legacy.requests, [])
            self.assertEqual([req['path'] for req in selected.requests], [
                '/custom/notes', '/custom/delegate', '/custom/notes', '/custom/summary', '/custom/notes', '/custom/notes',
            ])
            self.assertTrue(all(req['headers']['x-tower-extension-id'] == 'archive-first' for req in selected.requests))
            self.assertEqual(selected.requests[0]['headers']['x-board-token'], 'expired-token')
            self.assertEqual(selected.requests[1]['headers']['x-board-token'], selected.expected_token)
            first.unlink()
            second.unlink()
            self.assertIsNone(archive_bridge.notify_turn_runbook_notes('root', turn_id='no-capability', notes=[NOTE]))
            self.assertEqual(legacy.requests, [])
            hook_only.unlink()
            self.assertEqual(archive_bridge.notify_turn_runbook_notes('root', turn_id='legacy', notes=[NOTE]), {'ok': True})
        record, = legacy.requests
        self.assertEqual(record['path'], NOTE_ROUTE)
        self.assertNotIn('x-tower-extension-id', record['headers'])

    def test_extract_bounded_notes_and_strip_from_display(self):
        raw = f'已验证\n\n{note_block(NOTE)}\n{note_block(NOTE.replace(chr(10), chr(13) + chr(10)))}\n{note_block(" ")}'
        self.assertEqual(teams.extract_runbook_notes(raw), [NOTE])
        self.assertEqual(teams.clean_display_reply(raw), '已验证')
        partial = '已验证\n<tower-runbook-note>\n尚在流式输出'
        self.assertEqual(teams.clean_display_reply(partial), partial)
        self.assertEqual(teams.strip_runbook_notes(partial, strip_open_tail=True), '已验证\n')
        self.assertEqual(teams.strip_runbook_notes(None), '')
        self.assertEqual(teams.extract_runbook_notes('<tower-runbook-note>仅半截'), [])
        self.assertEqual(teams.extract_runbook_notes(None), [])
        clipped, = teams.extract_runbook_notes(note_block('长' * 900))
        self.assertEqual(len(clipped), 768)
        self.assertTrue(clipped.endswith('…'))
        self.assertEqual(len(teams.extract_runbook_notes('\n'.join(note_block(str(i)) for i in range(20)))), 8)
        raw_wait = '<tower-wait>等待报告</tower-wait>\n' + note_block(NOTE)
        self.assertEqual(teams.parse_wait_directive(raw_wait), '等待报告')

    def test_prose_and_malformed_notes_keep_the_following_controls(self):
        verdict = '<tower-verdict status="REVISE">保留原始审查原因</tower-verdict>'
        delegate = '<tower-delegate to="coder">修复边界</tower-delegate>'
        for mention in ('正文提到 <tower-runbook-note> 标记',
                         '核查了 `<tower-runbook-note>` 的提取逻辑',
                         '<tower-runbook-note>\n没有闭合'):
            with self.subTest(mention=mention):
                raw = '\n'.join([mention, '后续正文', verdict, delegate, '收尾正文'])
                self.assertEqual(teams.strip_runbook_notes(raw, strip_open_tail=True), raw)
                clean = teams.clean_display_reply(raw)
                self.assertTrue(clean.startswith(mention))
                self.assertIn('后续正文', clean)
                self.assertIn('收尾正文', clean)
                self.assertIn('保留原始审查原因', clean)
                control = teams.strip_runbook_notes(raw)
                self.assertEqual(teams.parse_verdict(control, default=None), ('REVISE', '保留原始审查原因'))
                self.assertEqual(team_orchestrator._extract_raw_delegation_mentions(raw), ['coder'])

    def test_only_closed_note_blocks_outside_markdown_code_are_extracted(self):
        examples = '\n'.join([
            '行内示例 ' + note_block('示例'),
            '`' + note_block('反引号包裹') + '`',
            '内联代码跨行 `说明\n' + note_block('跨行示例') + '\n说明`',
            '````xml', note_block('四反引号内的示例'), '```',
            note_block('较短围栏未关闭'), '````',
            '~~~xml', note_block('波浪号围栏示例'), '~~~',
        ])
        code_note = '```sh\nverify --ready\n```'
        raw = examples + '\n  ' + note_block(code_note) + '\n\t<tower-runbook-note>同一行</tower-runbook-note>'
        self.assertEqual(teams.extract_runbook_notes(raw), [code_note, '同一行'])
        self.assertEqual(teams.clean_display_reply(raw), examples)
        unfinished_fence = '```xml\n<tower-runbook-note>\n仅用于展示'
        self.assertEqual(teams.strip_runbook_notes(unfinished_fence, strip_open_tail=True), unfinished_fence)

    def test_empty_notes_skip_http_and_summary_keeps_original_shape(self):
        with patch.object(archive_bridge, '_post_json') as post:
            self.assertIsNone(archive_bridge.notify_turn_runbook_notes('root', turn_id='turn', notes=[' ', None, '\n']))
            self.assertIsNone(archive_bridge.notify_turn_runbook_notes('root', turn_id='turn', notes=[]))
            post.assert_not_called()
            archive_bridge.notify_pipeline_summary('root', turn_id='turn', prompt='P', answer='A', runbook_notes=[' '])
            self.assertNotIn('runbook_notes', post.call_args.args[1])
            self.assertEqual(post.call_args.kwargs['timeout'], 0.8)

    def test_turn_post_uses_bounded_payload_and_loopback_fail_open(self):
        def handle_route(path, body, headers):
            return (503, {'error': 'unavailable'}) if body['turn_id'] == 'error' else (200, {'ok': True})

        server = archive_tests._MockLarkAIServer(handler_fn=handle_route)
        self.addCleanup(server.close)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'token').write_text(server.expected_token, encoding='utf-8')
            with patch.dict(os.environ, {
                'LARKAI_BACKEND_URL': server.url, 'LARKAI_DATA_DIR': tmp, 'LARKAI_BRIDGE_DISABLED': '0',
            }):
                oversized = [f'{i}-' + '字' * 1000 for i in range(15)]
                res = archive_bridge.notify_turn_runbook_notes(
                    'root', turn_id='turn', worker_session_id='lead', workspace='/test/workspace',
                    notes=[' ', NOTE, '  ' + NOTE + '\n', *oversized],
                )
                self.assertEqual(res, {'ok': True})
                self.assertIsNone(archive_bridge.notify_turn_runbook_notes('root', turn_id='error', notes=[NOTE]))
                with patch.dict(os.environ, {'LARKAI_BACKEND_URL': 'https://example.invalid'}), \
                        patch.object(archive_bridge.urllib_request, 'build_opener') as opener:
                    self.assertIsNone(archive_bridge.notify_turn_runbook_notes('root', turn_id='remote', notes=[NOTE]))
                    opener.assert_not_called()
        self.assertEqual(len(server.requests), 2)
        request = server.requests[0]
        self.assertEqual(request['path'], NOTE_ROUTE)
        self.assertEqual(request['headers']['x-board-token'], server.expected_token)
        self.assertEqual(request['headers']['host'], f'127.0.0.1:{server.port}')
        body = request['body']
        notes = body.pop('notes')
        self.assertEqual(body, {'v': 1, 'root_session_id': 'root', 'worker_session_id': 'lead',
                                'turn_id': 'turn', 'workspace': '/test/workspace'})
        self.assertEqual(notes[0], NOTE)
        self.assertEqual(notes.count(NOTE), 1)
        self.assertEqual(sum(map(len, notes)), 4096)
        self.assertTrue(all(len(note) <= 768 and note.endswith('…') for note in notes[1:]))


class RunbookCompletionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = archive_tests.TeamArchivePolicyTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.server = archive_tests._MockLarkAIServer()
        self.addCleanup(self.server.close)
        env = patch.dict(os.environ, {
            'LARKAI_BACKEND_URL': self.server.url, 'LARKAI_DATA_DIR': str(self.fixture.larkai_dir),
            'LARKAI_BRIDGE_DISABLED': '0',
        })
        env.start()
        self.addCleanup(env.stop)

    def run_turn(self, sid, executor, prompt='完成核验'):
        req_id = team_orchestrator.start_team_turn(self.fixture.board, sid, prompt=prompt, worker_executor=executor)
        self.assertTrue(archive_tests._wait_until(lambda: not team_orchestrator.is_team_run_active(sid)))
        state = teams.public_session_info(sid, data_dir=self.fixture.data)
        self.assertEqual(state['status'], 'idle', state.get('last_error'))
        self.assertIsNone(state['last_error'])
        return req_id

    def posts(self, route):
        return [req['body'] for req in self.server.requests if req['path'] == route]

    def test_dynamic_completion_aggregates_subrole_notes_from_current_turn_only(self):
        sid = '21212121-0000-4000-8000-000000000001'
        cfg = teams.daily_dev_preset()
        cfg['final_gate']['enabled'] = False
        self.fixture._register_team_session(sid, cfg, bind_role_id='lead')
        teams.append_ledger_entry(sid, 'role_reply', note_block('历史回执'), role_id='coder')
        lead_replies = iter([
            '核查了 `<tower-runbook-note>` 的写法。\n先验证再收口。\n'
            '<tower-delegate to="coder">实现并核验操作方法</tower-delegate>',
            '总控已完成核验',
        ])
        prompts = {}

        def executor(role, full_prompt, instruction_text):
            prompts.setdefault(role['id'], []).append(full_prompt)
            if role['id'] == 'lead':
                return next(lead_replies), sid
            teams.append_ledger_entry(sid, 'system', note_block('非角色账本条目'))
            return ('\n'.join(['编码自检完成', note_block(NOTE), note_block(OTHER_NOTE), note_block(NOTE)]),
                    '21212121-0000-4000-8000-000000000002')

        turn_id = self.run_turn(sid, executor)
        self.assertEqual(self.posts(NOTE_ROUTE), [{
            'v': 1, 'root_session_id': sid, 'turn_id': turn_id, 'worker_session_id': sid,
            'notes': [NOTE, OTHER_NOTE], 'workspace': str(self.fixture.workspace),
        }])
        self.assertEqual(self.posts(SUMMARY_ROUTE), [])
        self.assertIn('<tower-runbook-note>', prompts['coder'][0])
        self.assertNotIn('<tower-runbook-note>', prompts['lead'][0])
        messages = read_transcript(self.fixture.board, sid)['messages']
        role_replies = [m['text'] for m in messages if (m.get('team_meta') or {}).get('kind') == 'role_reply']
        self.assertIn('编码自检完成', role_replies)
        self.assertTrue(any('先验证再收口。' in reply for reply in role_replies))
        self.assertTrue(all('verify --running' not in reply for reply in role_replies))

    def test_pipeline_completion_attaches_notes_and_keeps_summary_when_push_raises(self):
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'fast-dev')
        coder_sid = '22222222-0000-4000-8000-000000000003'

        def executor(role, full_prompt, instruction_text):
            if role['id'] == 'coder':
                return '已实现\n' + note_block(NOTE), coder_sid
            return ('审查通过 <tower-verdict status="PASS">自检完成</tower-verdict>\n' + note_block(NOTE),
                    '22222222-0000-4000-8000-000000000004')

        sid = '22222222-0000-4000-8000-000000000001'
        self.fixture._register_team_session(sid, cfg)
        turn_id = self.run_turn(sid, executor)
        sent, = self.posts(NOTE_ROUTE)
        self.assertEqual((sent['turn_id'], sent['worker_session_id'], sent['notes']), (turn_id, coder_sid, [NOTE]))
        summary, = self.posts(SUMMARY_ROUTE)
        self.assertEqual((summary['root_session_id'], summary['turn_id'], summary['runbook_notes']), (sid, turn_id, [NOTE]))
        self.assertIn('审查通过', summary['answer'])
        self.assertNotIn('verify --running', summary['answer'])

        failing_sid = '22222222-0000-4000-8000-000000000002'
        self.fixture._register_team_session(failing_sid, cfg)
        with patch.object(archive_bridge, 'notify_turn_runbook_notes', side_effect=RuntimeError('bridge failure')) as push:
            retry_turn = self.run_turn(failing_sid, executor, prompt='再次核验')
            push.assert_called_once()
        self.assertEqual(len(self.posts(NOTE_ROUTE)), 1)
        self.assertEqual(len(self.posts(SUMMARY_ROUTE)), 2)
        self.assertEqual(self.posts(SUMMARY_ROUTE)[-1]['turn_id'], retry_turn)
        self.assertEqual(self.posts(SUMMARY_ROUTE)[-1]['runbook_notes'], [NOTE])
