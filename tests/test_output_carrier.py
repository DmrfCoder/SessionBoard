"""End-to-end tests for per-turn output_carrier board guidance switching."""
import http.client
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import antigravity_followups as agy_queue
import antigravity_launch
import cli_turn_runner
import claude_launch
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import dispatch as core_dispatch
from tatai.core import followup_state, nodes as cross_nodes, prompts, team_orchestrator, teams
from tatai.hosts.antigravity import app as agy_app
from tatai.hosts.codex import turns as codex_turns
from tatai.web.handler import Handler
from tatai.web.handlers import antigravity as agy_handlers
from tatai.web.handlers import codex as codex_handlers
from tatai.web.handlers import followups as followup_handlers
from tatai.web.handlers import teams as team_handlers
from tatai.web.handlers import worktree


SID_CODEX = '01955555-5555-7555-8555-555555555501'
SID_CLAUDE = '01955555-5555-7555-8555-555555555502'
SID_AGY = '01955555-5555-7555-8555-555555555503'
SID_TEAM = '01955555-5555-7555-8555-555555555504'
PROJ_ID = '11111111-2222-4333-8444-555555555555'
MERMAID_REPLY = '流程如下。\n\n```mermaid\ngraph TD\nA --> B\n```'


class PromptCarrierContractTests(unittest.TestCase):
    def test_single_point_carrier_predicate_and_helpers(self):
        for carrier in ('feishu_group_reply', 'feishu_dm_card', ' FEISHU_GROUP_REPLY ', 'Feishu_Dm_Card'):
            with self.subTest(carrier=carrier):
                self.assertFalse(prompts.should_append_board_guidance(carrier))
                self.assertEqual(prompts.with_visual_guidance('你好', host='codex', output_carrier=carrier), '你好')
                self.assertEqual(prompts.with_reply_style('你好', output_carrier=carrier), '你好')

        for carrier in (None, '', '   ', 'admin_web', 'tower_board', 'unknown_carrier', 123, {'a': 1}):
            with self.subTest(carrier=carrier):
                self.assertTrue(prompts.should_append_board_guidance(carrier))
                vis = prompts.with_visual_guidance('你好', host='codex', output_carrier=carrier)
                self.assertIn(prompts.VISUAL_GUIDANCE_START, vis)
                self.assertIn(prompts.visual_guidance_text('codex'), vis)
                styled = prompts.with_reply_style(vis, output_carrier=carrier)
                self.assertIn(prompts.REPLY_STYLE_START, styled)
                self.assertIn(prompts.USER_REPLY_STYLE_RULE, styled)


class TeamVisualCarrierTests(unittest.TestCase):
    def test_non_compact_and_compact_team_prompts_respect_per_turn_carrier(self):
        config = teams.tiered_dev_preset()
        coord = next(r for r in config['roles'] if r['id'] == '3-1')
        coder = next(r for r in config['roles'] if r['id'] == '2-1')

        with patch.object(teams, 'list_ledger_entries', return_value=[]):
            feishu_coord, _ = teams.build_worker_prompt_with_delta(
                'carrier-team', config, coord, '处理群消息', is_coordinator=True, output_carrier='feishu_group_reply',
            )
            board_coord, _ = teams.build_worker_prompt_with_delta(
                'carrier-team', config, coord, '处理看板消息', is_coordinator=True, output_carrier='admin_web',
            )
            feishu_coder, _ = teams.build_worker_prompt_with_delta(
                'carrier-team', config, coder, '写代码', is_coordinator=False, output_carrier='feishu_dm_card',
            )
            default_coder, _ = teams.build_worker_prompt_with_delta(
                'carrier-team', config, coder, '写代码', is_coordinator=False,
            )

        self.assertNotIn(prompts.compact_visual_guidance_text(), feishu_coord)
        self.assertNotIn(teams._COORDINATOR_USER_REPLY_RULE, feishu_coord)
        self.assertIn(prompts.compact_visual_guidance_text(), board_coord)
        self.assertIn(teams._COORDINATOR_USER_REPLY_RULE, board_coord)
        self.assertNotIn(prompts.visual_guidance_text(), feishu_coder)
        self.assertIn(prompts.visual_guidance_text(), default_coder)

        # Compact lifecycle: turn 1 cold feishu skips and does NOT mark visual version delivered;
        # turn 2 hot admin_web injects once; turn 3 hot feishu skips again.
        state = dict(
            enabled=True,
            blackboard_text='',
            blackboard_version=0,
            rules_version=teams.COMPACT_PROMPT_RULES_VERSION,
            visual_rules_version=teams.COMPACT_VISUAL_RULES_VERSION,
            is_cold_session=True,
        )
        with patch.object(teams, 'list_ledger_entries', return_value=[]):
            t1, _ = teams.build_worker_prompt_with_delta(
                'carrier-team', config, coord, '飞书首轮', is_coordinator=True,
                lifecycle_state=state, output_carrier='feishu_group_reply',
            )
            self.assertNotIn(prompts.compact_visual_guidance_text(), t1)
            self.assertFalse(state['visual_guidance_injected'])
            self.assertEqual(state['last_injected_visual_version'], '')

            state['is_cold_session'] = False
            t2, _ = teams.build_worker_prompt_with_delta(
                'carrier-team', config, coord, '看板次轮', is_coordinator=True,
                lifecycle_state=state, output_carrier='admin_web',
            )
            self.assertIn(prompts.compact_visual_guidance_text(), t2)
            self.assertTrue(state['visual_guidance_injected'])
            self.assertEqual(state['last_injected_visual_version'], teams.COMPACT_VISUAL_RULES_VERSION)

            t3, _ = teams.build_worker_prompt_with_delta(
                'carrier-team', config, coord, '飞书三轮', is_coordinator=True,
                lifecycle_state=state, output_carrier='feishu_dm_card',
            )
            self.assertNotIn(prompts.compact_visual_guidance_text(), t3)
            self.assertFalse(state['visual_guidance_injected'])


class OutputCarrierHttpAndOutboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir(parents=True)
        self.project = self.root / 'proj'
        self.project.mkdir()
        self.rollouts = self.root / 'rollouts'
        self.rollouts.mkdir()
        (self.rollouts / f'{SID_CODEX}.jsonl').write_text(
            json.dumps({'timestamp': '2026-01-01T00:00:00Z', 'type': 'session_meta', 'payload': {'id': SID_CODEX}}) + '\n',
            encoding='utf-8',
        )
        self.db_path = self.data / 'session-hosts.sqlite3'
        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'SESSIONS_DIR', self.rollouts),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived-sessions.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads' / '.drafts'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.db_path),
            patch.object(core_board, 'observation_boundary', return_value=1.0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        followup_outbox._bump_cache()

        self.board = core_board.Board(('127.0.0.1', 0), Handler)
        if self.board.server_port == 50543:
            alt = core_board.Board(('127.0.0.1', 0), Handler)
            self.board.server_close()
            self.board = alt
        self.addCleanup(self.board.server_close)
        self.port = self.board.server_port
        now = time.time()
        session_hosts.register('claude', SID_CLAUDE, str(self.project))
        session_hosts.register('antigravity', SID_AGY, str(self.project))
        self.claude_sid = session_hosts.canonical('claude', SID_CLAUDE)
        self.agy_sid = session_hosts.canonical('antigravity', SID_AGY)
        with self.board.lock:
            self.board.sessions[SID_CODEX] = {
                'session_id': SID_CODEX, 'provider': 'codex', 'title': 'Codex',
                'cwd': str(self.project), 'project_name': 'proj', 'status': 'completed',
                'created_at': now - 20, 'updated_at': now - 5, 'last_activity_at': now - 5,
                'observed_by_board': True,
            }
            self.board.rollout_paths[SID_CODEX] = self.rollouts / f'{SID_CODEX}.jsonl'
            self.board.sessions[self.claude_sid] = {
                'session_id': self.claude_sid, 'provider': 'claude', 'native_session_id': SID_CLAUDE,
                'title': 'Claude', 'cwd': str(self.project), 'project_name': 'proj', 'status': 'completed',
                'created_at': now - 20, 'updated_at': now - 5, 'last_activity_at': now - 5,
                'observed_by_board': True,
            }
            self.board.sessions[self.agy_sid] = {
                'session_id': self.agy_sid, 'provider': 'antigravity', 'native_session_id': SID_AGY,
                'title': 'AGY', 'cwd': str(self.project), 'project_name': 'proj', 'status': 'completed',
                'endpoint': 'antigravity_cli',
                'created_at': now - 20, 'updated_at': now - 5, 'last_activity_at': now - 5,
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
            return resp.status, json.loads(resp.read().decode('utf-8'))
        finally:
            conn.close()

    def test_first_turn_threads_across_codex_claude_antigravity_and_team(self):
        # 1) Codex
        project_resp = {'project': {'name': 'proj', 'roots': [{'path': str(self.project)}]}}
        with patch.object(codex_handlers, 'query_app_server', return_value=[project_resp]), \
                patch.object(codex_handlers, 'AppServerBridge') as bridge:
            bridge.return_value.start_error = None
            bridge.return_value.task_id = '01955555-5555-7555-8555-555555555511'
            st, _ = self.call('POST', '/api/threads', {
                'host': 'codex', 'projectId': PROJ_ID, 'prompt': '飞书首轮', 'worktree_mode': 'direct',
                'output_carrier': 'feishu_group_reply',
            })
            self.assertEqual(st, 201)
            self.assertNotIn(prompts.VISUAL_GUIDANCE_START, bridge.return_value.prompt)
            self.assertNotIn(prompts.REPLY_STYLE_START, bridge.return_value.prompt)
            self.assertNotIn('output_carrier', self.board.sessions[bridge.return_value.task_id])

            bridge.return_value.task_id = '01955555-5555-7555-8555-555555555512'
            st, _ = self.call('POST', '/api/threads', {
                'host': 'codex', 'projectId': PROJ_ID, 'prompt': '看板首轮', 'worktree_mode': 'direct',
                'output_carrier': 'admin_web',
            })
            self.assertEqual(st, 201)
            self.assertIn(prompts.VISUAL_GUIDANCE_START, bridge.return_value.prompt)
            self.assertIn(prompts.REPLY_STYLE_START, bridge.return_value.prompt)

        # 2) Claude
        with patch.object(claude_launch, 'trusted_projects', return_value=[{'rootPath': str(self.project)}]), \
                patch.object(cli_turn_runner, 'build_claude_command', return_value=['/bin/claude', '-p']) as build_cmd, \
                patch.object(cli_turn_runner, 'CliTurnRunner'):
            st, _ = self.call('POST', '/api/threads', {
                'host': 'claude', 'projectId': str(self.project), 'prompt': '飞书私聊首轮',
                'worktree_mode': 'direct', 'output_carrier': 'feishu_dm_card',
            })
            self.assertEqual(st, 201)
            self.assertNotIn(prompts.VISUAL_GUIDANCE_START, build_cmd.call_args.args[1])
            self.assertNotIn(prompts.REPLY_STYLE_START, build_cmd.call_args.args[1])

            st, _ = self.call('POST', '/api/threads', {
                'host': 'claude', 'projectId': str(self.project), 'prompt': '未知载体兼容',
                'worktree_mode': 'direct', 'output_carrier': 'future_channel',
            })
            self.assertEqual(st, 201)
            self.assertIn(prompts.VISUAL_GUIDANCE_START, build_cmd.call_args.args[1])
            self.assertIn(prompts.REPLY_STYLE_START, build_cmd.call_args.args[1])

        # 3) Antigravity (App sidecar + CLI)
        with patch.object(agy_handlers.folder_picker, 'inside_home', side_effect=lambda p: p), \
                patch.object(agy_handlers, 'get_antigravity_transport_mode', return_value='app'), \
                patch.object(agy_handlers, 'direct_bridge_available', return_value=True), \
                patch.object(agy_handlers, 'run_direct_agentapi_job', return_value={'ok': True, 'conversation_id': '01955555-5555-7555-8555-555555555513'}) as run_job:
            st, _ = self.call('POST', '/api/threads', {
                'host': 'antigravity', 'projectId': str(self.project), 'prompt': 'AGY飞书',
                'worktree_mode': 'direct', 'output_carrier': 'feishu_group_reply',
            })
            self.assertEqual(st, 201)
            delivered = run_job.call_args.args[0]['prompt']
            self.assertNotIn(prompts.VISUAL_GUIDANCE_START, delivered)
            self.assertNotIn(prompts.REPLY_STYLE_START, delivered)

            st, _ = self.call('POST', '/api/threads', {
                'host': 'antigravity', 'projectId': str(self.project), 'prompt': 'AGY看板',
                'worktree_mode': 'direct', 'output_carrier': 'tower_board',
            })
            self.assertEqual(st, 201)
            delivered = run_job.call_args.args[0]['prompt']
            self.assertIn(prompts.VISUAL_GUIDANCE_START, delivered)
            self.assertIn(prompts.REPLY_STYLE_START, delivered)

        with patch.object(agy_handlers.folder_picker, 'inside_home', side_effect=lambda p: p), \
                patch.object(agy_handlers, 'get_antigravity_transport_mode', return_value='cli'), \
                patch.object(antigravity_launch, 'resolve_agy', return_value='/usr/local/bin/agy'), \
                patch.object(agy_handlers, '_use_legacy_agy_cli', return_value=True), \
                patch.object(cli_turn_runner, 'build_antigravity_command', return_value=['/usr/local/bin/agy']) as build_agy, \
                patch.object(cli_turn_runner, 'CliTurnRunner'):
            st, _ = self.call('POST', '/api/threads', {
                'host': 'antigravity', 'projectId': str(self.project), 'prompt': 'AGY CLI飞书',
                'worktree_mode': 'direct', 'output_carrier': 'feishu_dm_card',
            })
            self.assertEqual(st, 201)
            self.assertNotIn(prompts.VISUAL_GUIDANCE_START, build_agy.call_args.args[1])
            self.assertNotIn(prompts.REPLY_STYLE_START, build_agy.call_args.args[1])

        # 4) Team
        with patch.object(team_handlers, '_resolve_team_workspace_root', return_value=(str(self.project), 'proj')), \
                patch.object(claude_launch, 'is_trusted', return_value=True), \
                patch.object(team_orchestrator, 'start_team_turn') as start_team:
            st, _ = self.call('POST', '/api/threads', {
                'host': 'team', 'folderPath': str(self.project), 'prompt': '团队飞书首轮',
                'team': teams.daily_dev_preset(), 'worktree_mode': 'direct',
                'output_carrier': 'feishu_group_reply',
            })
            self.assertEqual(st, 201)
            self.assertEqual(start_team.call_args.kwargs['output_carrier'], 'feishu_group_reply')

    def test_alternating_three_turns_on_same_session_codex_and_claude(self):
        # Codex: turn 1 feishu_group_reply -> turn 2 admin_web (or omitted) -> turn 3 feishu_dm_card
        captured = []

        def fake_launch_codex(board, sid, spec):
            captured.append(spec['prompt'])
            with board.lock:
                board.sessions[sid]['status'] = 'completed'
                board.followups[sid]['status'] = 'completed'

        with patch.object(followup_handlers, 'launch_cli_followup_spec', side_effect=fake_launch_codex):
            st1, _ = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
                'prompt': '第一轮飞书群', 'output_carrier': 'feishu_group_reply',
                'client_request_id': 'req_alt_turn_1',
            })
            st2, _ = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
                'prompt': '第二轮网页看板', 'output_carrier': 'admin_web',
                'client_request_id': 'req_alt_turn_2',
            })
            st3, _ = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
                'prompt': '第三轮飞书私聊', 'output_carrier': 'feishu_dm_card',
                'client_request_id': 'req_alt_turn_3',
            })
            st4, _ = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
                'prompt': '第四轮省略字段', 'client_request_id': 'req_alt_turn_4',
            })
        self.assertEqual((st1, st2, st3, st4), (202, 202, 202, 202))
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, captured[0])
        self.assertNotIn(prompts.REPLY_STYLE_START, captured[0])
        self.assertIn(prompts.VISUAL_GUIDANCE_START, captured[1])
        self.assertIn(prompts.REPLY_STYLE_START, captured[1])
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, captured[2])
        self.assertNotIn(prompts.REPLY_STYLE_START, captured[2])
        self.assertIn(prompts.VISUAL_GUIDANCE_START, captured[3])
        self.assertIn(prompts.REPLY_STYLE_START, captured[3])

        # Claude: same 3-turn alternation
        claude_captured = []

        def fake_launch_claude(board, sid, spec):
            claude_captured.append(spec['prompt'])
            with board.lock:
                board.sessions[sid]['status'] = 'completed'
                board.followups[sid]['status'] = 'completed'

        with patch.object(followup_handlers, 'launch_cli_followup_spec', side_effect=fake_launch_claude):
            for idx, carrier in enumerate(('feishu_group_reply', None, 'feishu_dm_card'), start=1):
                body = {'prompt': f'Claude轮次{idx}', 'client_request_id': f'req_claude_alt_{idx}'}
                if carrier is not None:
                    body['output_carrier'] = carrier
                st, _ = self.call('POST', f'/api/sessions/{self.claude_sid}/followup', body)
                self.assertEqual(st, 202)
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, claude_captured[0])
        self.assertNotIn(prompts.REPLY_STYLE_START, claude_captured[0])
        self.assertIn(prompts.VISUAL_GUIDANCE_START, claude_captured[1])
        self.assertIn(prompts.REPLY_STYLE_START, claude_captured[1])
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, claude_captured[2])
        self.assertNotIn(prompts.REPLY_STYLE_START, claude_captured[2])

    def test_queued_edit_send_now_steer_retry_and_outbox_recovery(self):
        # Put Codex session into running state with a mock steer-capable bridge
        fake_bridge = MagicMock()
        fake_bridge.steer.return_value = {'ok': True}
        fake_bridge.pending_questions.return_value = []
        with self.board.lock:
            self.board.sessions[SID_CODEX]['status'] = 'running'
            self.board.followups[SID_CODEX] = {
                'provider': 'codex', 'status': 'running', 'client_request_id': 'req_in_flight_0',
                'bridge': fake_bridge, 'updated_at': time.time(),
            }

        # Queue two items: one feishu_group_reply, one admin_web
        st1, d1 = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
            'prompt': '排队飞书原始', 'output_carrier': 'feishu_group_reply',
            'client_request_id': 'req_queued_feishu',
        })
        st2, d2 = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
            'prompt': '排队看板原始', 'output_carrier': 'admin_web',
            'client_request_id': 'req_queued_board',
        })
        self.assertEqual((st1, st2), (202, 202))
        self.assertTrue(d1['queued'])
        self.assertTrue(d2['queued'])

        # Edit queued feishu item WITHOUT passing output_carrier -> MUST preserve feishu_group_reply
        st_edit, _ = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
            'edit_queued': 'req_queued_feishu', 'prompt': '排队飞书修改后',
        })
        self.assertEqual(st_edit, 200)
        q_items = followup_state.queued_followups_list(self.board, SID_CODEX)
        feishu_spec = next(x for x in q_items if x['request_id'] == 'req_queued_feishu')
        board_spec = next(x for x in q_items if x['request_id'] == 'req_queued_board')
        self.assertEqual(feishu_spec['output_carrier'], 'feishu_group_reply')
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, feishu_spec['prompt'])
        self.assertNotIn(prompts.REPLY_STYLE_START, feishu_spec['prompt'])
        self.assertIn(prompts.VISUAL_GUIDANCE_START, board_spec['prompt'])
        self.assertIn(prompts.REPLY_STYLE_START, board_spec['prompt'])

        # Outbox recovery: wipe in-memory queue and kv, recover purely from SQLite board_outbox
        self.board.pending_cli_followups.clear()
        followup_state.persist_queued_cli_followups(self.board)
        restored = followup_state.restore_queued_cli_followups(self.board)
        by_id = {x['request_id']: x for x in restored[SID_CODEX]}
        self.assertEqual(by_id['req_queued_feishu']['output_carrier'], 'feishu_group_reply')
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, by_id['req_queued_feishu']['prompt'])
        self.assertNotIn(prompts.REPLY_STYLE_START, by_id['req_queued_feishu']['prompt'])
        self.assertEqual(by_id['req_queued_board']['output_carrier'], 'admin_web')
        self.assertIn(prompts.VISUAL_GUIDANCE_START, by_id['req_queued_board']['prompt'])
        self.assertIn(prompts.REPLY_STYLE_START, by_id['req_queued_board']['prompt'])

        # send_now (mid-turn steer) on recovered feishu item keeps board tails suppressed
        with patch.object(followup_handlers, 'session_supports_mid_turn_followup', return_value=True):
            st_now, d_now = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
                'send_now': 'req_queued_feishu',
            })
        self.assertEqual(st_now, 200, d_now)
        self.assertTrue(d_now['mid_turn'])
        steered_prompt = fake_bridge.steer.call_args.args[0]
        self.assertIn('排队飞书修改后', steered_prompt)
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, steered_prompt)
        self.assertNotIn(prompts.REPLY_STYLE_START, steered_prompt)

        # Retry with retry_of on idle session honors the retry turn's carrier
        with self.board.lock:
            self.board.sessions[SID_CODEX]['status'] = 'completed'
            self.board.followups.pop(SID_CODEX, None)
            self.board.pending_cli_followups.pop(SID_CODEX, None)
        retried = []
        with patch.object(followup_handlers, 'launch_cli_followup_spec', side_effect=lambda b, s, sp: retried.append(sp)):
            st_retry, _ = self.call('POST', f'/api/sessions/{SID_CODEX}/followup', {
                'prompt': '失败重试飞书', 'retry_of': 'req_queued_board',
                'output_carrier': 'feishu_dm_card', 'client_request_id': 'req_retry_feishu',
            })
        self.assertEqual(st_retry, 202)
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, retried[0]['prompt'])
        self.assertNotIn(prompts.REPLY_STYLE_START, retried[0]['prompt'])

    def test_legacy_outbox_schema_migrates_output_carrier_column(self):
        # Create a legacy board_outbox table without output_carrier column
        if self.db_path.exists():
            self.db_path.unlink()
        conn = sqlite3.connect(self.db_path)
        conn.executescript('''
            CREATE TABLE board_outbox(
              request_id TEXT PRIMARY KEY,
              session_id TEXT NOT NULL,
              provider TEXT NOT NULL,
              text TEXT NOT NULL,
              image_ids_json TEXT NOT NULL DEFAULT '[]',
              quote_json TEXT,
              referenced_sessions_json TEXT NOT NULL DEFAULT '[]',
              model TEXT,
              effort TEXT,
              state TEXT NOT NULL,
              stopped INTEGER NOT NULL DEFAULT 0,
              error TEXT,
              baseline_count INTEGER NOT NULL DEFAULT 0,
              baseline_matches INTEGER NOT NULL DEFAULT 0,
              landed INTEGER NOT NULL DEFAULT 0,
              created_at REAL NOT NULL,
              updated_at REAL NOT NULL
            );
        ''')
        conn.commit()
        conn.close()
        followup_outbox._bump_cache()

        followup_outbox.upsert(
            'req_migrated_1', SID_CODEX, 'codex', '迁移后飞书消息',
            output_carrier='feishu_dm_card', state='queued',
        )
        rows = followup_outbox.list_unlanded_by_session(for_recovery=True)[SID_CODEX]
        self.assertEqual(rows[0]['output_carrier'], 'feishu_dm_card')
        spec = followup_state._rebuild_spec_from_outbox(self.board, SID_CODEX, rows[0])
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, spec['prompt'])
        self.assertNotIn(prompts.REPLY_STYLE_START, spec['prompt'])

    def test_cross_node_followup_and_peer_thread_preserve_output_carrier(self):
        sanitized = cross_nodes.sanitize_controlled_followup_payload({
            'prompt': '跨节点飞书追问',
            'output_carrier': 'feishu_group_reply',
            'feishu_broadcast': True,
        })
        self.assertEqual(sanitized['output_carrier'], 'feishu_group_reply')
        self.assertNotIn('feishu_broadcast', sanitized)

        fake_hub = MagicMock()
        fake_hub.list_peers.return_value = [{'id': 'p' * 43, 'alias': 'mac'}]
        fake_hub.has_peer.return_value = True
        fake_hub.proxy_http.return_value = (202, [('Content-Type', 'application/json')], b'{"ok": true}')
        with patch.object(self.board, 'peer_hub', return_value=fake_hub):
            st, _ = self.call('POST', f'/api/nodes/mac/sessions/{SID_CODEX}/followup', {
                'prompt': '跨节点代理追问',
                'output_carrier': 'feishu_dm_card',
            })
            self.assertEqual(st, 202)
            forwarded_followup = json.loads(fake_hub.proxy_http.call_args.kwargs['body'].decode('utf-8'))
            self.assertEqual(forwarded_followup['output_carrier'], 'feishu_dm_card')

            st_t, _ = self.call('POST', f'/api/peers/{"p" * 43}/api/threads', {
                'projectId': PROJ_ID,
                'prompt': '跨节点建会话',
                'output_carrier': 'feishu_group_reply',
            })
            self.assertEqual(st_t, 202)
            forwarded_thread = json.loads(fake_hub.proxy_http.call_args.kwargs['body'].decode('utf-8'))
            self.assertEqual(forwarded_thread['output_carrier'], 'feishu_group_reply')

    def test_antigravity_alternating_turns_and_mid_turn_send_now_preserve_carrier(self):
        captured = []

        def fake_launch_agy(board, sid, spec):
            captured.append(spec['prompt'])
            with board.lock:
                board.sessions[sid]['status'] = 'completed'
                board.followups[sid]['status'] = 'completed'

        with patch.object(followup_handlers, 'effective_antigravity_transport', return_value='cli'), \
                patch.object(followup_handlers, 'launch_cli_followup_spec', side_effect=fake_launch_agy):
            for idx, carrier in enumerate(('feishu_group_reply', '', 'feishu_dm_card'), start=1):
                st, _ = self.call('POST', f'/api/sessions/{self.agy_sid}/followup', {
                    'prompt': f'AGY轮次{idx}',
                    'output_carrier': carrier,
                    'client_request_id': f'req_agy_alt_{idx}',
                })
                self.assertEqual(st, 202)
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, captured[0])
        self.assertNotIn(prompts.REPLY_STYLE_START, captured[0])
        self.assertIn(prompts.VISUAL_GUIDANCE_START, captured[1])
        self.assertIn(prompts.REPLY_STYLE_START, captured[1])
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, captured[2])
        self.assertNotIn(prompts.REPLY_STYLE_START, captured[2])

        # Also verify App-sidecar direct transport honors alternating carriers
        app_captured = []

        def fake_direct_send(_board, **kw):
            app_captured.append(kw['prompt'])
            with self.board.lock:
                self.board.sessions[self.agy_sid]['status'] = 'completed'
                self.board.followups[self.agy_sid]['status'] = 'completed'

        with patch.object(followup_handlers, 'effective_antigravity_transport', return_value='app'), \
                patch.object(followup_handlers, 'direct_bridge_available', return_value=True), \
                patch.object(followup_handlers, 'start_direct_antigravity_send', side_effect=fake_direct_send):
            for idx, carrier in enumerate(('feishu_group_reply', 'tower_board', 'feishu_dm_card'), start=1):
                st, _ = self.call('POST', f'/api/sessions/{self.agy_sid}/followup', {
                    'prompt': f'AGYApp轮次{idx}',
                    'output_carrier': carrier,
                    'client_request_id': f'req_agy_app_alt_{idx}',
                })
                self.assertEqual(st, 202)
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, app_captured[0])
        self.assertNotIn(prompts.REPLY_STYLE_START, app_captured[0])
        self.assertIn(prompts.VISUAL_GUIDANCE_START, app_captured[1])
        self.assertIn(prompts.REPLY_STYLE_START, app_captured[1])
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, app_captured[2])
        self.assertNotIn(prompts.REPLY_STYLE_START, app_captured[2])

        # Queue while running and send_now mid-turn via Antigravity bridge
        with self.board.lock:
            self.board.sessions[self.agy_sid]['status'] = 'running'
            self.board.followups[self.agy_sid] = {
                'provider': 'antigravity', 'status': 'running', 'client_request_id': 'req_agy_inflight',
                'updated_at': time.time(),
            }
        with patch.object(followup_handlers, 'effective_antigravity_transport', return_value='cli'):
            st_q, dq = self.call('POST', f'/api/sessions/{self.agy_sid}/followup', {
                'prompt': 'AGY插话飞书', 'output_carrier': 'feishu_dm_card',
                'client_request_id': 'req_agy_steer_feishu',
            })
        self.assertEqual(st_q, 202)
        self.assertTrue(dq['queued'])
        with patch.object(followup_handlers, 'effective_antigravity_transport', return_value='cli'), \
                patch.object(followup_handlers, 'session_supports_mid_turn_followup', return_value=True), \
                patch.object(followup_handlers, 'send_antigravity_mid_turn_followup', return_value={'ok': True}) as send_mid:
            st_now, d_now = self.call('POST', f'/api/sessions/{self.agy_sid}/followup', {
                'send_now': 'req_agy_steer_feishu',
            })
        self.assertEqual(st_now, 200, d_now)
        self.assertTrue(d_now['mid_turn'])
        sent_spec = send_mid.call_args.args[2]
        self.assertIn('AGY插话飞书', sent_spec['prompt'])
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, sent_spec['prompt'])
        self.assertNotIn(prompts.REPLY_STYLE_START, sent_spec['prompt'])

    def add_team_root(self, status='completed'):
        now = time.time()
        with self.board.lock:
            self.board.sessions[SID_TEAM] = {
                'session_id': SID_TEAM, 'provider': 'codex', 'is_team_root': True,
                'title': 'Team', 'cwd': str(self.project), 'project_name': 'proj',
                'status': status, 'created_at': now - 10, 'updated_at': now,
                'last_activity_at': now, 'observed_by_board': True,
            }

    def test_team_queued_edit_and_dispatch_preserve_per_turn_carrier(self):
        self.add_team_root(status='running')
        teams.enable_team_session(SID_TEAM, teams.daily_dev_preset(), virtual_root=True)
        teams.update_team_state(SID_TEAM, status='running')

        st_q, dq = self.call('POST', f'/api/sessions/{SID_TEAM}/followup', {
            'prompt': '团队排队飞书消息', 'output_carrier': 'feishu_group_reply',
            'client_request_id': 'req_team_q_feishu',
        })
        self.assertEqual(st_q, 202, dq)
        self.assertTrue(dq['queued'])

        # Edit queued team message without output_carrier -> preserves feishu_group_reply
        st_e, _ = self.call('POST', f'/api/sessions/{SID_TEAM}/followup', {
            'edit_queued': 'req_team_q_feishu', 'prompt': '团队排队飞书改后',
        })
        self.assertEqual(st_e, 200)

        # Mark idle and dispatch queued team turn -> start_team_turn receives feishu_group_reply
        with self.board.lock:
            self.board.sessions[SID_TEAM]['status'] = 'completed'
        teams.update_team_state(SID_TEAM, status='idle')
        with patch.object(team_orchestrator, 'start_team_turn', return_value='req_team_q_feishu') as start_team:
            core_dispatch.dispatch_ready_cli_followups(self.board, team_session_id=SID_TEAM)
        start_team.assert_called_once()
        self.assertEqual(start_team.call_args.kwargs['output_carrier'], 'feishu_group_reply')

    def test_team_operations_forward_the_requested_carrier(self):
        self.add_team_root()
        path = f'/api/sessions/{SID_TEAM}/team'
        with (
            patch.object(claude_launch, 'is_trusted', return_value=True),
            patch.object(team_orchestrator, 'start_team_turn', return_value='team_request') as start,
        ):
            status, result = self.call('POST', path, {
                'action': 'enable', 'team': teams.daily_dev_preset(), 'prompt': '初始指令',
                'output_carrier': 'feishu_group_reply',
            })
            self.assertEqual(status, 200, result)
            self.assertEqual(start.call_args.kwargs['output_carrier'], 'feishu_group_reply')

            teams.update_team_state(SID_TEAM, status='paused_checkpoint', checkpoint={'checkpoint_id': 'test-pause'})
            status, result = self.call('POST', path, {
                'action': 'continue_checkpoint', 'checkpoint_id': 'test-pause', 'output_carrier': 'admin_web',
            })
            self.assertEqual(status, 202, result)
            self.assertTrue(start.call_args.kwargs['resume_checkpoint'])
            self.assertEqual(start.call_args.kwargs['output_carrier'], 'admin_web')

            status, result = self.call('POST', path, {
                'action': 'retry', 'prompt': '重试指令', 'output_carrier': 'feishu_dm_card',
            })
            self.assertEqual(status, 202, result)
            self.assertFalse(start.call_args.kwargs['record_user_entry'])
            self.assertEqual(start.call_args.kwargs['output_carrier'], 'feishu_dm_card')
            self.assertEqual(start.call_count, 3)

    def test_cross_node_direct_http_followup_preserves_output_carrier(self):
        config = self.data / 'direct-nodes.json'
        config.write_text(json.dumps({'nodes': [{
            'alias': 'direct-test', 'base_url': f'http://127.0.0.1:{self.port}', 'token': self.board.token,
        }]}), encoding='utf-8')
        config.chmod(0o600)
        with patch.object(followup_handlers, 'launch_cli_followup_spec') as launch:
            status, result = self.call('POST', f'/api/nodes/direct-test/sessions/{SID_CODEX}/followup', {
                'prompt': '直连节点追问', 'output_carrier': 'feishu_dm_card', 'client_request_id': 'req_direct_carrier',
            })
        self.assertEqual(status, 202, result)
        launch.assert_called_once()
        spec = launch.call_args.args[2]
        self.assertEqual(spec['output_carrier'], 'feishu_dm_card')
        self.assertNotIn(prompts.VISUAL_GUIDANCE_START, spec['prompt'])
        self.assertNotIn(prompts.REPLY_STYLE_START, spec['prompt'])

    def test_team_mermaid_guard_depends_on_the_turn_carrier(self):
        self.add_team_root()
        request = '请解释流程'
        for mode in ('pipeline', 'dynamic'):
            for carrier in (' FEISHU_GROUP_REPLY ', 'feishu_dm_card', 'admin_web', None):
                with self.subTest(mode=mode, carrier=carrier):
                    config = teams.daily_dev_preset()
                    config.update(mode=mode, final_gate={'enabled': False})
                    teams.enable_team_session(SID_TEAM, config, virtual_root=True)
                    config = teams.get_team_session(SID_TEAM)['config']
                    role = next(role for role in config['roles'] if role['id'] == 'lead')
                    seq = teams.append_ledger_entry(SID_TEAM, 'user', request)
                    ctx = team_orchestrator._TeamRunContext(threading.Event(), mode, output_carrier=carrier)
                    worker = MagicMock(return_value=(MERMAID_REPLY, 'mermaid-worker'))
                    options = dict(user_goal=request, turn_user_text=request, turn_start_seq=seq, worker_executor=worker)
                    with patch.dict(team_orchestrator._active_runs, {SID_TEAM: ctx}):
                        if mode == 'pipeline':
                            outcome = team_orchestrator._run_pipeline_flow(
                                self.board, SID_TEAM, config, request, stage_plan=[{'role_id': role['id']}], **options,
                            )
                        else:
                            outcome = team_orchestrator._run_dynamic_flow(
                                self.board, SID_TEAM, config, role, request, **options,
                            )
                    self.assertEqual(outcome, 'completed')
                    entries = teams.list_ledger_entries(SID_TEAM, after_seq=seq)
                    replies = [entry['text'] for entry in entries if entry['entry_kind'] == 'role_reply']
                    guards = [entry for entry in entries if entry['meta'].get('unsolicited_mermaid_guard')]
                    if carrier in ('admin_web', None):
                        self.assertEqual(worker.call_count, 2)
                        self.assertIn('`html-visual`', worker.call_args.args[2])
                        self.assertEqual(len(guards), 1)
                        self.assertEqual(len(replies), 1)
                        self.assertIn('流程如下。', replies[0])
                        self.assertFalse(teams.contains_mermaid_fence(replies[0]))
                    else:
                        self.assertEqual(worker.call_count, 1)
                        self.assertEqual(guards, [])
                        self.assertEqual(replies, [MERMAID_REPLY])

    def test_team_checkpoints_preserve_carrier_and_new_turns_use_their_own(self):
        self.add_team_root()
        config = teams.daily_dev_preset()
        config['final_gate'] = {'enabled': False}
        teams.enable_team_session(SID_TEAM, config, virtual_root=True)
        config = teams.get_team_session(SID_TEAM)['config']
        role = next(role for role in config['roles'] if role['id'] == 'lead')
        ctx = team_orchestrator._TeamRunContext(threading.Event(), 'dynamic', output_carrier='feishu_group_reply')
        pause = team_orchestrator._HarnessUnavailablePause(role=role, host='codex', reason='测试通道暂停')
        with patch.dict(team_orchestrator._active_runs, {SID_TEAM: ctx}):
            team_orchestrator._save_inflight_checkpoint(SID_TEAM, {'pending_instruction': '继续检查'})
            state = teams.get_team_session(SID_TEAM)['state']
            self.assertEqual(state['inflight_checkpoint']['output_carrier'], 'feishu_group_reply')
            team_orchestrator._save_inflight_checkpoint(SID_TEAM, {'output_carrier': 'admin_web'})
            state = teams.get_team_session(SID_TEAM)['state']
            self.assertEqual(state['inflight_checkpoint']['output_carrier'], 'admin_web')
            team_orchestrator._record_harness_pause_checkpoint(
                self.board, SID_TEAM, pause, dynamic_resume_role_id=role['id'],
                pending_instruction='继续检查', user_goal='解释流程',
            )
        checkpoint = teams.get_team_session(SID_TEAM)['state']['checkpoint']
        self.assertEqual(checkpoint['output_carrier'], 'feishu_group_reply')

        for resume, overrides, expected, board_guidance in (
            (True, {}, 'feishu_group_reply', False),
            (True, {'output_carrier': ' admin_web '}, 'admin_web', True),
            (True, {'output_carrier': ''}, None, True),
            (False, {}, None, True),
            (False, {'output_carrier': 'admin_web'}, 'admin_web', True),
        ):
            with self.subTest(resume=resume, overrides=overrides):
                teams.update_team_state(SID_TEAM, status='paused_checkpoint', checkpoint=checkpoint)
                with (
                    patch.object(team_orchestrator, '_dispatch_next_team_followup'),
                    patch.object(worktree, 'dispatch_ready_worktree_auto_merges'),
                    patch.object(team_orchestrator, '_save_inflight_checkpoint',
                                 wraps=team_orchestrator._save_inflight_checkpoint) as save,
                ):
                    observed = []

                    def worker(_role, prompt, _instruction):
                        state = teams.get_team_session(SID_TEAM)['state']
                        observed.append((state['inflight_checkpoint'].get('output_carrier'), prompt))
                        return '检查完成。', 'checkpoint-worker'

                    team_orchestrator.start_team_turn(
                        self.board, SID_TEAM, prompt='请解释流程', resume_checkpoint=resume,
                        worker_executor=worker, **overrides,
                    )
                    self.join_team_turn()
                    save.assert_called()
                    self.assertEqual(save.call_args_list[0].args[1].get('output_carrier'), expected)
                state = teams.get_team_session(SID_TEAM)['state']
                self.assertEqual(state['last_turn_outcome'], 'completed', state.get('last_error'))
                self.assertEqual(len(observed), 1)
                actual, prompt = observed[0]
                self.assertEqual(actual, expected)
                self.assertEqual(teams._worker_visual_guidance(role) in prompt, board_guidance)
                self.assertEqual(teams._COORDINATOR_USER_REPLY_RULE in prompt, board_guidance)

    def join_team_turn(self):
        name = f'team-orch-{SID_TEAM[:8]}'
        for thread in threading.enumerate():
            if thread.name == name:
                thread.join(5)
                self.assertFalse(thread.is_alive(), '团队回合未在测试清理前结束')

    def test_feishu_mid_turn_reply_keeps_mermaid_during_admin_web_turn(self):
        prompt, replies = self._run_mid_turn_mermaid_reply('admin_web', 'feishu_dm_card', '请解释当前流程')
        self.assertNotIn(prompts.compact_visual_guidance_text(), prompt)
        self.assertNotIn(prompts.visual_guidance_text(), prompt)
        self.assertNotIn(teams._COORDINATOR_USER_REPLY_RULE, prompt)
        self.assertIn(MERMAID_REPLY, replies)

    def test_admin_web_mid_turn_reply_filters_mermaid_during_feishu_turn(self):
        prompt, replies = self._run_mid_turn_mermaid_reply('feishu_group_reply', 'admin_web', '请解释当前流程')
        self.assertIn(prompts.visual_guidance_text(), prompt)
        self.assertIn(teams._COORDINATOR_USER_REPLY_RULE, prompt)
        self.assertTrue(any('流程如下。' in reply for reply in replies))
        self.assertFalse(any(teams.contains_mermaid_fence(reply) for reply in replies))

    def test_admin_web_mid_turn_reply_keeps_explicitly_requested_mermaid(self):
        prompt, replies = self._run_mid_turn_mermaid_reply('admin_web', 'admin_web', '请用 Mermaid 画当前流程')
        self.assertIn(prompts.visual_guidance_text(), prompt)
        self.assertIn(MERMAID_REPLY, replies)

    def _run_mid_turn_mermaid_reply(self, turn_carrier, followup_carrier, question):
        self.add_team_root()
        config = teams.daily_dev_preset()
        config['final_gate'] = {'enabled': False}
        teams.enable_team_session(SID_TEAM, config, virtual_root=True)
        release_worker = threading.Event()
        worker_started = threading.Event()
        followup_committed = threading.Event()
        followup_prompts = []
        commit_reply = team_orchestrator._commit_role_reply

        def worker(role, prompt, instruction, *, on_worker_bound=None):
            if role['id'] == 'researcher':
                on_worker_bound('research-worker')
                worker_started.set()
                if not release_worker.wait(5):
                    raise RuntimeError('测试未释放在途子任务')
                return '检查完成。', 'research-worker'
            if instruction == '执行现有任务':
                return '<tower-delegate to="researcher" slice="scan">检查现状</tower-delegate>', 'coordinator'
            if '用户最新中途追问' in instruction:
                followup_prompts.append(prompt)
                return MERMAID_REPLY, 'coordinator'
            return '整轮完成。', 'coordinator'

        def observe_commit(*args, **kwargs):
            commit_reply(*args, **kwargs)
            if args[3]['clean_reply'] == MERMAID_REPLY:
                followup_committed.set()

        with (
            patch.object(team_orchestrator, '_dispatch_next_team_followup'),
            patch.object(worktree, 'dispatch_ready_worktree_auto_merges'),
            patch.object(team_orchestrator, '_commit_role_reply', side_effect=observe_commit),
        ):
            try:
                team_orchestrator.start_team_turn(
                    self.board, SID_TEAM, prompt='执行现有任务', output_carrier=turn_carrier, worker_executor=worker,
                )
                self.assertTrue(worker_started.wait(5))
                result = team_orchestrator.send_team_mid_turn_followup(self.board, SID_TEAM, {
                    'request_id': 'req_mid_turn_carrier', 'prompt': question,
                    'clean_prompt': question, 'output_carrier': followup_carrier,
                })
                self.assertEqual(result.get('mode'), 'wake_coordinator', result)
                self.assertTrue(followup_committed.wait(5))
            finally:
                release_worker.set()
                self.join_team_turn()
        self.assertEqual(len(followup_prompts), 1)
        entries = teams.list_ledger_entries(SID_TEAM)
        self.assertFalse(any(entry['meta'].get('unsolicited_mermaid_guard') for entry in entries))
        return followup_prompts[0], [entry['text'] for entry in entries if entry['entry_kind'] == 'role_reply']


if __name__ == '__main__':
    unittest.main()
