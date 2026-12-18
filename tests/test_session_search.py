from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import quote_plus
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import antigravity_sessions
from antigravity_followups import delivery_text
import claude_sessions
import cli_continuations
import session_hosts

from tatai import paths
from tatai.core import session_search, teams, turn_triggers, worktree_guard
from tatai.core.transcripts import read_transcript
from tatai.hosts.registry import get_adapter
from tatai.web import auth, handler
from tatai.web.handlers.worktree import antigravity_worktree_prompt, main_readonly_prompt, worktree_deploy_prompt

SID, OTHER, ARCHIVED, WORKER, CHILD = (str(UUID(int=i)) for i in range(1, 6))
STAMP = '2026-12-01T12:34:56Z'
SEARCH = '/api/sessions/search'


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')


def codex_message(text, role='user', timestamp=STAMP):
    return {'type': 'response_item', 'timestamp': timestamp, 'payload': {
        'type': 'message', 'role': role,
        'content': [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}],
    }}


class SessionSearchTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module, updates in (
            (paths, {'DATA_DIR': self.folder, 'SESSIONS_DIR': self.folder / 'codex'}),
            (session_hosts, {'DATA_DIR': self.folder, 'DB': self.folder / 'hosts.sqlite3'}),
            (claude_sessions, {'PROJECTS_DIR': self.folder / 'claude'}),
            (antigravity_sessions, {'GEMINI_HOME': self.folder / 'gemini'}),
        ):
            for key, value in updates.items():
                self.enterContext(patch.object(module, key, value))
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={}, transcripts={}, rollout_paths={},
                                     claude_transcripts={}, antigravity_transcripts={}, archived_sessions={})

    def add_session(self, sid=SID, *, provider='codex', updated_at=1, **fields):
        self.board.sessions[sid] = {
            'session_id': sid, 'provider': provider, 'native_session_id': sid,
            'status': 'completed', 'updated_at': updated_at, 'observed_by_board': True, **fields,
        }

    def codex(self, sid, *records, **fields):
        self.add_session(sid, **fields)
        path = paths.SESSIONS_DIR / f'rollout-{sid}.jsonl'
        write_jsonl(path, records)
        self.board.rollout_paths[sid] = path
        return path

    def search(self, query, **kwargs):
        return session_search.search_sessions(self.board, query, **kwargs)

    def test_search_reads_each_host_through_its_transcript_reader(self):
        self.codex(SID, codex_message('Codex 联合消息'))
        self.add_session(OTHER, provider='claude', updated_at=2)
        self.add_session(ARCHIVED, provider='antigravity', updated_at=3)
        self.add_session(WORKER, provider='trae', updated_at=4)
        claude_path = self.folder / 'claude' / 'project' / f'{OTHER}.jsonl'
        self.board.claude_transcripts[OTHER] = claude_path
        write_jsonl(claude_path, [
            {'type': 'user', 'origin': {'kind': 'human'}, 'timestamp': STAMP,
             'message': {'role': 'user', 'content': 'Claude 联合消息'}},
            {'type': 'user', 'timestamp': STAMP,
             'message': {'role': 'user', 'content': [{'type': 'tool_result', 'content': 'tool-only-private'}]}},
        ])
        agy_path = (self.folder / 'gemini' / 'antigravity' / 'brain' / ARCHIVED
                    / '.system_generated' / 'logs' / 'transcript_full.jsonl')
        self.board.antigravity_transcripts[ARCHIVED] = agy_path
        write_jsonl(agy_path, [
            {'step_index': 0, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': STAMP,
             'content': 'Antigravity 联合消息'},
        ])
        with closing(session_hosts.database()) as conn:
            conn.execute('INSERT INTO trae_messages(session_id,turn_id,role,text,timestamp) VALUES(?,?,?,?,?)',
                         (WORKER, 'turn', 'assistant', 'TRAE 联合消息', 1796128496))
        result = self.search('联合消息')
        self.assertFalse(result['truncated'])
        self.assertEqual([(m['session_id'], m['role'], m['snippet']) for m in result['matches']], [
            (WORKER, 'assistant', 'TRAE 联合消息'), (ARCHIVED, 'user', 'Antigravity 联合消息'),
            (OTHER, 'user', 'Claude 联合消息'), (SID, 'user', 'Codex 联合消息'),
        ])
        self.assertEqual(self.search('tool-only-private')['matches'], [])

    def test_matches_include_public_session_metadata(self):
        self.codex(SID, codex_message('发布检索词'), title='原始标题', custom_title=' 自定义标题 ',
                   project_name='应用项目')
        self.codex(OTHER, codex_message('发布检索词'),
                   title='历史标题\n\n<tower-referenced-sessions>截断的引用正文')
        integrator = {'session_id': CHILD, 'title': '集成与发布', 'project_name': '应用项目',
                      'provider': 'team', 'is_repo_integrator': True}
        event = {'role': 'event', 'kind': 'worktree_deploy_event', 'text': '发布检索词'}
        with patch('tatai.core.worktree_integrator.integrator_session_views', return_value=[integrator]), \
             patch('tatai.core.transcripts.read_transcript', return_value={'messages': [event]}):
            matches = {row['session_id']: row for row in self.search('发布检索词')['matches']}

        self.assertEqual(
            [(row['title'], row['project_name'], row['provider']) for row in
             (matches[SID], matches[OTHER], matches[CHILD])],
            [('自定义标题', '应用项目', 'codex'), ('历史标题', '', 'codex'), ('集成与发布', '应用项目', 'team')],
        )
        self.assertNotIn('is_repo_integrator', matches[SID])
        self.assertIs(matches[CHILD]['is_repo_integrator'], True)

    def test_reference_blocks_are_excluded_from_search(self):
        for block, suffix in (
            ('<tower-referenced-sessions>仅来自被引用会话</tower-referenced-sessions>', ' 后续正文'),
            ('<tower-referenced-sessions><tower-referenced-sessions>嵌套历史'
             '</tower-referenced-sessions>仅来自被引用会话</tower-referenced-sessions>', ' 后续正文'),
            ('<tower-referenced-sessions>仅来自被引用会话', ''),
        ):
            with self.subTest(block=block):
                message = {'role': 'user', 'text': f'当前会话问题 {block}{suffix}'}
                indexed = session_search._index_message(message)
                self.assertEqual(indexed.text, '当前会话问题' + suffix)

        self.codex(SID, codex_message(
            '当前会话问题\n\n<tower-referenced-sessions>仅来自被引用会话</tower-referenced-sessions>'))
        self.assertEqual(self.search('当前会话问题')['matches'][0]['snippet'], '当前会话问题')
        self.assertEqual(self.search('仅来自被引用会话')['matches'], [])

    def test_history_hides_worktree_injection_in_bubbles_titles_and_search_previews(self):
        record = {'managed_by_tower': True, 'repo_root': '/fixture/main',
                  'worktree_path': '/fixture/isolated checkout', 'branch_name': 'tower/test', 'meta': {}}
        self.codex(SID, codex_message(worktree_deploy_prompt('Codex 修改筛选', record)))
        self.add_session(OTHER, provider='claude')
        claude_path = self.folder / 'claude' / 'project' / f'{OTHER}.jsonl'
        self.board.claude_transcripts[OTHER] = claude_path
        legacy = worktree_guard.WORKTREE_DEPLOY_NOTICE
        write_jsonl(claude_path, [
            {'type': 'user', 'timestamp': STAMP, 'message': {'role': 'user', 'content': legacy}},
            {'type': 'user', 'timestamp': STAMP,
             'message': {'role': 'user', 'content': legacy + '\n\nClaude 修改筛选'}},
        ])
        self.add_session(ARCHIVED, provider='antigravity')
        agy_path = (self.folder / 'gemini' / 'antigravity' / 'brain' / ARCHIVED
                    / '.system_generated' / 'logs' / 'transcript_full.jsonl')
        self.board.antigravity_transcripts[ARCHIVED] = agy_path
        workspace = f"请在工作目录 {record['worktree_path']} 下处理以下任务：\n\n"
        first_prompt = antigravity_worktree_prompt(workspace + 'Antigravity 修改筛选', record)
        next_prompt = antigravity_worktree_prompt('继续执行', record)
        discussion = '分析以下规则\n<tower-worktree-context>\n引用原文\n</tower-worktree-context>'
        write_jsonl(agy_path, [
            {'step_index': 0, 'type': 'SYSTEM_MESSAGE', 'created_at': STAMP,
             'content': delivery_text(first_prompt, 'request_01')},
            {'step_index': 1, 'type': 'SYSTEM_MESSAGE', 'created_at': STAMP,
             'content': delivery_text(next_prompt, 'request_02')},
            {'step_index': 2, 'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'created_at': STAMP,
             'content': main_readonly_prompt(discussion)},
        ])

        for sid, host, expected in (
            (SID, 'codex', ['Codex 修改筛选']),
            (OTHER, 'claude', ['Claude 修改筛选']),
            (ARCHIVED, 'antigravity', ['Antigravity 修改筛选', '继续执行', discussion]),
        ):
            with self.subTest(host=host):
                bubbles = get_adapter(host).read_messages(self.board, sid)['messages']
                self.assertEqual([row['text'] for row in bubbles if row['role'] == 'user'], expected)

        self.assertEqual(antigravity_sessions.first_title(agy_path), 'Antigravity 修改筛选')
        result = self.search('修改筛选')
        self.assertEqual({entry['snippet'] for entry in result['matches']},
                         {'Codex 修改筛选', 'Claude 修改筛选', 'Antigravity 修改筛选'})
        for term in ('禁止直接读取', '只能在隔离目录开发和验证', '下处理以下任务', '主仓只读问答模式'):
            self.assertEqual(self.search(term)['matches'], [])
        self.assertIn('引用原文', self.search('引用原文')['matches'][0]['snippet'])

    def test_search_cleans_raw_worktree_prompts_from_historical_ledger(self):
        self.add_session(is_team_root=True)
        teams.enable_team_session(SID, teams.daily_dev_preset(), virtual_root=True)
        teams.append_ledger_entry(SID, 'user', main_readonly_prompt('台账预览'))
        raw = main_readonly_prompt('导入单模型消息')
        teams.append_ledger_entry(SID, 'user', raw, meta={
            'single_model_message': {'role': 'user', 'text': raw, 'timestamp': STAMP},
        })
        messages = read_transcript(self.board, SID, ledger_only=True)['messages']
        self.assertEqual([row['text'] for row in messages if row['role'] == 'user'], ['台账预览', '导入单模型消息'])
        self.assertEqual(self.search('台账预览')['matches'][0]['snippet'], '台账预览')
        self.assertEqual(self.search('主仓只读问答模式')['matches'], [])

    def test_search_indexes_only_public_trigger_summary_and_note(self):
        self.add_session(is_team_root=True)
        teams.enable_team_session(SID, teams.daily_dev_preset(), virtual_root=True)
        watch_json = '{"remaining_wakeups": 2, "stdout_tail": "探针日志"}'
        for trigger in (
            turn_triggers.build_async_watch_trigger(
                {'name': '云端作业'}, {}, prompt=watch_json, context=json.loads(watch_json),
            ),
            turn_triggers.build_gate_rework_trigger({}, prompt=watch_json, note='先修回放'),
        ):
            teams.append_ledger_entry(SID, 'system_trigger', watch_json, meta={'trigger': trigger})
        teams.append_ledger_entry(SID, 'user', f'禁止重复提交\n<tower-async-watch>\n{watch_json}\n</tower-async-watch>')
        teams.append_ledger_entry(SID, 'user', f'旧返修模板\n{watch_json}\n我的补充要求：补测冷启动',
                                  meta={'gate_rework': True})
        teams.append_ledger_entry(SID, 'user', '旧部署回执模板',
                                  meta={'internal_worktree_task': 'post_deploy_continue'})
        teams.append_ledger_entry(SID, 'user', '旧审查修复模板', meta={'async_review_fix': True})

        for term in ('remaining_wakeups', 'stdout_tail', '禁止重复提交', '旧返修模板', '旧部署回执模板', '旧审查修复模板'):
            self.assertEqual(self.search(term)['matches'], [], term)
        for term in ('云端作业', '剩余唤醒 2 次', '先修回放', '补测冷启动', '发布终态回执', '后台审查修复'):
            self.assertEqual(self.search(term)['matches'][0]['role'], 'event', term)

    def test_search_projects_stored_trigger_and_legacy_native_workflow(self):
        self.codex(SID, codex_message('<session-board-request>req_trigger</session-board-request>\n内部原始模板'))
        self.assertEqual(self.search('内部原始模板')['matches'][0]['role'], 'user')
        trigger = turn_triggers.build_trigger_payload('schedule', summary='远端巡检', prompt='内部原始模板')
        turn_triggers.record_turn_trigger(SID, 'req_trigger', trigger, data_dir=self.folder)
        self.assertEqual(self.search('内部原始模板')['matches'], [])
        self.assertEqual(self.search('远端巡检')['matches'][0]['role'], 'event')

        self.add_session(OTHER, provider='antigravity')
        agy_path = self.folder / 'agy_transcript.jsonl'
        self.board.antigravity_transcripts[OTHER] = agy_path
        write_jsonl(agy_path, [{
            'step_index': 0, 'type': 'SYSTEM_MESSAGE', 'created_at': STAMP,
            'content': '<larkai-antigravity-native>旧工作流节点</larkai-antigravity-native>',
        }])
        workflow, = get_adapter('antigravity').read_messages(self.board, OTHER)['messages']
        projected, = turn_triggers.project_system_trigger_messages(self.board, SID, [workflow])
        self.assertEqual(projected['trigger']['kind'], 'workflow')
        self.assertEqual(projected['trigger']['prompt'], workflow['text'])
        self.assertEqual(self.search('旧工作流节点')['matches'][0]['role'], 'event')

    def test_multiterm_matches_prefer_latest_complete_message_and_clip_snippet(self):
        long_text = '前' * 160 + '\n SEARCH 中文！ C++ \t' + '后' * 160
        self.codex(SID, codex_message('search 中文！ C++ 旧', timestamp='2026-12-01T12:00:00Z'),
                   codex_message(long_text, 'assistant'),
                   codex_message('search 部分词', timestamp='2026-12-01T13:00:00Z'))
        self.codex(OTHER, codex_message('search'), codex_message('中文！ 和 C++', 'assistant', '2026-12-01T14:00:00Z'))
        self.codex(ARCHIVED, codex_message('search 中文！'))
        result = self.search('  sEaRcH   中文！ c++  ')
        self.assertEqual(result['query'], 'sEaRcH   中文！ c++')
        matches = {m['session_id']: m for m in result['matches']}
        self.assertEqual(set(matches), {SID, OTHER})
        full = matches[SID]
        self.assertEqual((full['match_count'], full['role'], full['timestamp']), (3, 'assistant', STAMP))
        self.assertIn('SEARCH 中文！ C++', full['snippet'])
        self.assertTrue(full['snippet'].startswith('…') and full['snippet'].endswith('…'))
        self.assertLessEqual(len(full['snippet']), 120)
        self.assertEqual(matches[OTHER]['snippet'], '中文！ 和 C++')
        self.assertEqual(matches[OTHER]['match_count'], 2)

    def test_casefold_expansion_keeps_hit_in_snippet(self):
        self.codex(SID, codex_message('ß' * 200 + ' Straße ' + '后' * 300))
        self.assertIn('Straße', self.search('STRASSE')['matches'][0]['snippet'])

    def test_ledger_messages_merge_with_native_and_drop_protocol_and_events(self):
        preset = teams.daily_dev_preset()
        teams.enable_team_session(SID, preset)
        self.codex(SID, codex_message('共享正文'),
                   codex_message('<tower-team-context><tower-archive-policy>{"user_input": false}'
                                 '</tower-archive-policy></tower-team-context>隐藏调度内容'),
                   codex_message('原始可见 <SESSION-BOARD-REQUEST>secret_request</SESSION-BOARD-REQUEST> 正文'))
        teams.append_ledger_entry(SID, 'user', '共享正文')
        teams.append_ledger_entry(SID, 'role_reply',
                                  '<tower-team-context>secret_context <tower-delegate to="a">secret_child'
                                  '</tower-delegate></tower-team-context> 协作结论 '
                                  '<tower-verdict status="PASS">secret_verdict</tower-verdict>'
                                  '<session-board-interaction>secret_interaction</session-board-interaction>'
                                  '<board-reply-language>secret_language</board-reply-language>'
                                  '<SYSTEM_MESSAGE>secret_system</SYSTEM_MESSAGE>'
                                  '<tower-delegate to="b">secret_delegate</tower-delegate>')
        teams.append_ledger_entry(SID, 'gate', '隐去编排事件')

        self.assertEqual(self.search('共享正文')['matches'][0]['match_count'], 1)
        self.assertEqual(self.search('协作结论')['matches'][0]['snippet'], '协作结论')
        self.assertEqual(self.search('原始可见')['matches'][0]['snippet'], '原始可见 正文')
        for term in ('secret_', 'tower-team-context', '隐藏调度内容', '隐去编排事件'):
            with self.subTest(term=term):
                self.assertEqual(self.search(term)['matches'], [])

    def test_visible_only_archives_and_limit_follow_latest_activity(self):
        self.codex(SID, codex_message('共同词'), updated_at=10, last_activity_at=25)
        self.codex(OTHER, codex_message('共同词'), updated_at=20)
        self.codex(ARCHIVED, codex_message('共同词'), updated_at=30)
        self.board.archived_sessions[ARCHIVED] = 40
        self.codex(WORKER, codex_message('共同词'), updated_at=50)
        self.codex(CHILD, codex_message('child term'), updated_at=60)
        flagged = str(UUID(int=6))
        self.codex(flagged, codex_message('共同词'), updated_at=70, is_team_worker=True)
        preset = teams.daily_dev_preset()
        teams.enable_team_session(SID, preset)
        teams.bind_worker_session(SID, 'coder', WORKER, 'codex', WORKER)
        cli_continuations.bind_child(OTHER, 'codex', CHILD)

        limited = self.search('共同词', limit=1)
        self.assertTrue(limited['truncated'])
        self.assertEqual([m['session_id'] for m in limited['matches']], [SID])
        self.assertEqual([m['session_id'] for m in self.search('共同词')['matches']], [SID, OTHER])
        self.assertEqual([m['session_id'] for m in self.search('共同词', include_archived=True)['matches']],
                         [ARCHIVED, SID, OTHER])
        self.assertEqual([m['session_id'] for m in self.search('child term')['matches']], [OTHER])

    def test_cache_hit_and_same_size_transcript_rewrite(self):
        rollout = self.codex(SID, codex_message('cached alpha'))
        adapter = session_search.get_adapter('codex')
        with patch.object(adapter, 'read_messages', wraps=adapter.read_messages) as read:
            self.assertEqual(len(self.search('alpha')['matches']), 1)
            self.assertEqual(len(self.search('cached')['matches']), 1)
            self.assertEqual(read.call_count, 1)
            before = rollout.stat()
            write_jsonl(rollout, [codex_message('cached blond')])
            os.utime(rollout, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
            self.assertEqual(rollout.stat().st_size, before.st_size)
            self.assertEqual(self.search('alpha')['matches'], [])
            self.assertEqual(len(self.search('blond')['matches']), 1)
            self.assertEqual(read.call_count, 2)

    def test_ledger_append_invalidates_cached_messages(self):
        self.add_session(is_team_root=True)
        preset = teams.daily_dev_preset()
        teams.enable_team_session(SID, preset, virtual_root=True)
        teams.append_ledger_entry(SID, 'user', '起始消息')
        with patch.object(teams, 'list_ledger_entries', wraps=teams.list_ledger_entries) as read:
            self.assertEqual(self.search('继续讨论')['matches'], [])
            self.assertEqual(len(self.search('起始')['matches']), 1)
            self.assertEqual(read.call_count, 1)
            teams.append_ledger_entry(SID, 'role_reply', '继续讨论')
            self.assertEqual(len(self.search('继续讨论')['matches']), 1)
            self.assertEqual(read.call_count, 2)

    def test_timeout_returns_matches_already_found(self):
        self.add_session(SID, updated_at=2)
        self.add_session(OTHER)
        blocked = threading.Event()
        released = threading.Event()
        finished = threading.Event()

        def messages(board, task, cache, deadline):
            if task['session_id'] == SID:
                return (session_search._index_message({'role': 'user', 'text': 'budget match'}),)
            blocked.set()
            released.wait(3)
            finished.set()
            return ()

        try:
            with patch.object(session_search, '_session_messages', side_effect=messages):
                result = self.search('budget', budget=0.5)
                self.assertTrue(blocked.is_set())
                self.assertFalse(finished.is_set())
                self.assertTrue(result['truncated'])
                self.assertEqual([m['session_id'] for m in result['matches']], [SID])
        finally:
            released.set()
            self.assertTrue(finished.wait(1))

    def test_http_search_allows_authenticated_callers_and_checks_parameters(self):
        self.codex(SID, codex_message('完整正文 HTTP'))
        listener = ThreadingHTTPServer(('127.0.0.1', 0), handler.Handler)
        listener.__dict__.update(vars(self.board))
        listener.token = 'fixture-local-token'
        listener.connector_token = 'fixture-relay-token'
        listener.auth = auth.AuthManager(listener.token, listener.connector_token, data_dir=self.folder, enforce=True)
        thread = threading.Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(listener.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(listener.shutdown)
        tool = {auth.HEADER_BOARD_TOKEN: listener.token}

        def call(target=SEARCH, headers=None):
            with closing(HTTPConnection('127.0.0.1', listener.server_port, timeout=4)) as connection:
                connection.request('GET', target, headers=headers or {})
                response = connection.getresponse()
                return response.status, json.loads(response.read())

        target = SEARCH + '?q=' + quote_plus(' 完整正文 HTTP ')
        cookie = {'Cookie': listener.auth.session_cookie_header().split(';', 1)[0]}
        remote = {
            auth.HEADER_CONNECTOR_TOKEN: listener.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.REMOTE_PRINCIPAL_VALUE,
            auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43,
        }
        self.assertEqual(call(target)[0], 401)
        for headers in (tool, cookie, remote):
            status, result = call(target, headers)
            self.assertEqual(status, 200)
            self.assertEqual(result['query'], '完整正文 HTTP')
            self.assertEqual(result['matches'][0]['session_id'], SID)
        empty = {'query': '', 'matches': [], 'truncated': False}
        self.assertEqual(call(headers=tool), (200, empty))
        self.assertEqual(call(SEARCH + '?q=+%20', tool), (200, empty))
        for query in ('q=x&limit=0', 'q=x&limit=201', 'q=x&limit=1.5', 'q=x&include_archived=yes',
                      'q=x&q=y', 'q=%FF', 'q=%', 'q=x%00y'):
            with self.subTest(query=query):
                self.assertEqual(call(SEARCH + '?' + query, tool)[0], 400)

        for mode in ('view', 'chat'):
            guest = auth.Principal(kind='share_guest', is_local=False, via='remote', device_id=None,
                                   authenticated=True, share_session_id=SID, share_mode=mode)
            with patch.object(handler.Handler, '_resolve_current_principal', return_value=(guest, None)):
                self.assertEqual(call(target)[0], 403)
                with patch.object(handler, 'authorize_request', return_value=None):
                    self.assertEqual(call(target), (403, {'error': 'forbidden'}))
