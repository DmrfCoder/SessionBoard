"""Unit tests for Phase 2: lightweight group + topic metadata and query contract."""
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import claude_launch
import cli_turn_runner
import folder_picker
from tatai import paths
from tatai.core import board as core_board
from tatai.core import events as core_events
from tatai.remote import routes as remote_routes
from tatai.web.handler import Handler
from tatai.web.handlers import sessions as session_handlers

SID_1 = '11111111-1111-4111-8111-111111111111'
SID_2 = '22222222-2222-4222-8222-222222222222'
SID_3 = '33333333-3333-4333-8333-333333333333'


class GroupTopicMetadataTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(claude_launch.real_path(tmp.name))
        self.data = self.root / 'data'
        self.data.mkdir(mode=0o700)
        self.work = self.root / 'work'
        self.work.mkdir()
        self.rollouts = self.root / 'sessions'
        self.rollouts.mkdir()
        self.rollout_1 = self.rollouts / f'{SID_1}.jsonl'
        self.rollout_1.write_text(json.dumps({
            'timestamp': '2026-12-20T10:00:00Z', 'type': 'response_item',
            'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': '完整原始对话内容绝不拼接进话题目录'}]},
        }) + '\n', encoding='utf-8')
        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'SESSIONS_DIR', self.rollouts),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads' / '.drafts'),
            patch.object(core_board, 'observation_boundary', return_value=1.0),
            patch.object(folder_picker, 'HOME', self.root),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.board = core_board.Board(('127.0.0.1', 0), Handler)
        self.addCleanup(self.board.server_close)
        self.port = self.board.server_port
        now = time.time()
        with self.board.lock:
            self.board.sessions[SID_1] = {
                'session_id': SID_1, 'provider': 'codex', 'title': '自动标题一',
                'cwd': str(self.work), 'project_name': 'work', 'status': 'completed',
                'created_at': now - 200, 'updated_at': now - 100, 'last_activity_at': now - 100,
                'observed_by_board': True,
            }
            self.board.rollout_paths[SID_1] = self.rollout_1
            self.board.sessions[SID_2] = {
                'session_id': SID_2, 'provider': 'codex', 'title': '自动标题二',
                'cwd': str(self.work), 'project_name': 'work', 'status': 'running',
                'created_at': now - 80, 'updated_at': now - 10, 'last_activity_at': now - 10,
                'observed_by_board': True,
            }
            self.board.sessions[SID_3] = {
                'session_id': SID_3, 'provider': 'codex', 'title': '普通项目会话',
                'cwd': str(self.work), 'project_name': 'work', 'status': 'completed',
                'created_at': now - 50, 'updated_at': now - 50, 'last_activity_at': now - 50,
                'observed_by_board': True,
            }
        t = threading.Thread(target=self.board.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join, 2)
        self.addCleanup(self.board.shutdown)

    def call(self, method, path, body=None):
        headers = {'X-Board-Token': self.board.token}
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode('utf-8'))
            return resp.status, data
        finally:
            conn.close()

    def test_topic_update_filter_recent_topics_and_backwards_compatibility(self):
        # Unfiltered list keeps existing sessions without topic metadata untouched.
        status, initial = self.call('GET', '/api/sessions')
        self.assertEqual(status, 200)
        self.assertNotIn('recent_topics', initial)
        by_id = {row['session_id']: row for row in initial['sessions']}
        self.assertNotIn('group_id', by_id[SID_3])

        # Tag SID_1 and SID_2 into the same group via POST and PUT /topic.
        sig_before = core_events.board_signature(self.board)
        st, res = self.call('POST', f'/api/sessions/{SID_1}/topic', {
            'group_id': 'oc_dev_group_1',
            'group_name': '研发值班群',
            'topic_key': 'topic_auth',
            'topic_title': '登录鉴权排查',
            'source_kind': 'feishu_group',
            'summary_one_liner': '定位到 token 过期刷新竞态，已给出修复方案。',
        })
        self.assertEqual(st, 200)
        self.assertTrue(res['ok'])
        self.assertEqual(res['topic']['group_id'], 'oc_dev_group_1')
        self.assertNotEqual(core_events.board_signature(self.board), sig_before)

        # Lightweight partial update only changes topic_title & summary_one_liner.
        st, res = self.call('PUT', f'/api/sessions/{SID_1}/topic', {
            'topic_title': '登录鉴权竞态修复',
            'summary_one_liner': '已完成单测验证，等待合回。',
        })
        self.assertEqual(st, 200)
        self.assertEqual(res['topic']['group_id'], 'oc_dev_group_1')
        self.assertEqual(res['topic']['topic_key'], 'topic_auth')
        self.assertEqual(res['topic']['topic_title'], '登录鉴权竞态修复')
        self.assertEqual(res['topic']['summary_one_liner'], '已完成单测验证，等待合回。')

        st, _ = self.call('POST', f'/api/sessions/{SID_2}/topic', {
            'group_id': 'oc_dev_group_1',
            'group_name': '研发值班群',
            'topic_key': 'topic_release',
            'topic_title': '灰度发布检查',
            'source_kind': 'feishu_group',
            'summary_one_liner': '正在检查监控告警指标。',
        })
        self.assertEqual(st, 200)

        # Filter by group_id returns ONLY that group's sessions + recent_topics ordered newest first.
        st, grouped = self.call('GET', '/api/sessions?group_id=oc_dev_group_1')
        self.assertEqual(st, 200)
        self.assertEqual(grouped['group_id'], 'oc_dev_group_1')
        self.assertEqual(grouped['group_name'], '研发值班群')
        self.assertEqual({row['session_id'] for row in grouped['sessions']}, {SID_1, SID_2})
        topics = grouped['recent_topics']
        self.assertEqual([item['session_id'] for item in topics], [SID_2, SID_1])
        self.assertEqual(
            set(topics[0].keys()),
            {'session_id', 'topic_title', 'topic_key', 'summary_one_liner', 'status', 'updated_at'},
        )
        self.assertEqual(topics[0]['topic_title'], '灰度发布检查')
        self.assertEqual(topics[1]['topic_title'], '登录鉴权竞态修复')
        # Confirm no full transcript text is concatenated into recent_topics.
        self.assertNotIn('完整原始对话内容绝不拼接进话题目录', json.dumps(topics, ensure_ascii=False))

        # topic_limit caps recent_topics.
        st, limited = self.call('GET', '/api/sessions?group_id=oc_dev_group_1&topic_limit=1')
        self.assertEqual(st, 200)
        self.assertEqual(len(limited['recent_topics']), 1)
        self.assertEqual(limited['recent_topics'][0]['session_id'], SID_2)

        # Messages endpoint with include_meta=1 exposes topic metadata.
        st, msg_payload = self.call('GET', f'/api/sessions/{SID_1}/messages?include_meta=1')
        self.assertEqual(st, 200)
        self.assertEqual(msg_payload['session_meta']['group_id'], 'oc_dev_group_1')
        self.assertEqual(msg_payload['session_meta']['topic_title'], '登录鉴权竞态修复')

        # Validation errors & 404.
        self.assertEqual(self.call('POST', f'/api/sessions/{SID_1}/topic', {'source_kind': 'slack'})[0], 400)
        self.assertEqual(self.call('POST', f'/api/sessions/{SID_1}/topic', {'group_id': 'bad id'})[0], 400)
        self.assertEqual(self.call('POST', f'/api/sessions/{SID_1}/topic', {})[0], 400)
        self.assertEqual(self.call('POST', '/api/sessions/99999999-9999-4999-8999-999999999999/topic', {'topic_title': 'x'})[0], 404)
        self.assertEqual(self.call('GET', '/api/sessions?source_kind=invalid')[0], 400)

        # Persists cleanly across fresh load from disk.
        self.board.session_topics = None
        reloaded = session_handlers.load_session_topics(self.board)
        self.assertEqual(reloaded[SID_1]['topic_title'], '登录鉴权竞态修复')

    def test_post_threads_accepts_and_validates_topic_metadata(self):
        # Reject invalid source_kind before launching anything.
        st, _ = self.call('POST', '/api/threads', {
            'host': 'claude',
            'folderPath': str(self.work),
            'prompt': '排查告警',
            'source_kind': 'unknown_channel',
        })
        self.assertEqual(st, 400)

        with patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p', '--', 'hi']),                 patch.object(cli_turn_runner, 'CliTurnRunner') as runner,                 patch.object(claude_launch, 'ensure_trusted_folder'):
            st, created = self.call('POST', '/api/threads', {
                'host': 'claude',
                'folderPath': str(self.work),
                'prompt': '排查 DevBox 内存告警',
                'group_id': 'oc_ops_99',
                'group_name': '运维群',
                'topic_key': 'oom_check',
                'topic_title': 'DevBox 内存排查',
                'source_kind': 'feishu_group',
                'summary_one_liner': '初始上报：内存占用超过 85%。',
            })
        self.assertEqual(st, 201)
        runner.return_value.start.assert_called_once()
        sid = created['threadId']
        self.assertEqual(created['session']['group_id'], 'oc_ops_99')
        self.assertEqual(created['session']['topic_title'], 'DevBox 内存排查')
        self.assertEqual(created['session']['source_kind'], 'feishu_group')

        st, filtered = self.call('GET', '/api/sessions?group_id=oc_ops_99')
        self.assertEqual(st, 200)
        self.assertEqual([t['session_id'] for t in filtered['recent_topics']], [sid])

    def test_remote_route_whitelist_covers_group_filter_and_topic_update(self):
        json_headers = [('content-type', 'application/json')]
        self.assertTrue(remote_routes.check_request('GET', '/api/sessions?group_id=oc_dev_1&source_kind=feishu_group&topic_limit=10', [], 0, {}).allowed)
        self.assertFalse(remote_routes.check_request('GET', '/api/sessions?source_kind=invalid', [], 0, {}).allowed)
        self.assertTrue(remote_routes.check_request('POST', f'/api/sessions/{SID_1}/topic', json_headers, 120, {}).allowed)
        self.assertTrue(remote_routes.check_request('PUT', f'/api/sessions/{SID_1}/topic', json_headers, 120, {}).allowed)


if __name__ == '__main__':
    unittest.main()

