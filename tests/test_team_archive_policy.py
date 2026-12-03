"""Unit and live loopback integration tests for the Multi-Model Problem Archive Delegation protocol.

Covers:
1. `resolve_role_archive_mode` across all presets (`daily-dev`, `smart-hub`, pipelines), operator heuristics,
   root worker binding, explicit `archive_mode` overrides, and `validate_role_spec` / `public_session_info` preservation.
2. `build_worker_prompt_with_delta` emitting single-line `<tower-archive-policy>{json}</tower-archive-policy>`
   right after `<tower-team-context>\\n`, accurate coordinator vs subordinate constraints, and clean envelope stripping.
3. Live local HTTP mock server verifying `POST /api/sessions/delegation` payload/headers and L4 security isolation
   warning entry appended to `team_ledger` + visible in `read_transcript` when `l4_blocked` is true.
4. Pipeline mode completion posting ONE consolidated summary to `POST /api/sessions/delegation-summary` (none at
   checkpoint pause, once after resume completes) while dynamic mode never posts to `delegation-summary`.
5. Fail-open resilience: unreachable backend, missing token, disabled env flag, HTTP 500 / malformed JSON,
   non-loopback token exfiltration guard, and unit-test `worker_executor` isolation.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

import confirmation_gate
import followup_outbox
import session_hosts
from tatai import paths
from tatai.core import archive_bridge, team_orchestrator, teams
from tatai.core import board as core_board
from tatai.core.transcripts import read_transcript
from tatai.web import handler as web_handler


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.025)
    return bool(predicate())


def _extract_archive_policy(full_prompt):
    """Parse `<tower-archive-policy>{...}</tower-archive-policy>` immediately after `<tower-team-context>\\n`."""
    prefix = '<tower-team-context>\n<tower-archive-policy>'
    if not full_prompt.startswith(prefix):
        raise AssertionError(f'prompt does not start with {prefix!r}: {full_prompt[:160]!r}')
    end_idx = full_prompt.index('</tower-archive-policy>')
    raw_json = full_prompt[len(prefix):end_idx]
    if '\n' in raw_json or '\r' in raw_json:
        raise AssertionError(f'policy tag JSON must be single-line, got: {raw_json!r}')
    return json.loads(raw_json)


class _MockLarkAIServer:
    """Thread-safe local HTTP server mimicking LarkAI `/api/sessions/delegation*` endpoints."""

    def __init__(self, expected_token='test-board-token-xyz', handler_fn=None):
        self.expected_token = expected_token
        self.handler_fn = handler_fn
        self.lock = threading.Lock()
        self.requests = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format_string, *args):
                return

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                raw = self.rfile.read(length) if length > 0 else b''
                try:
                    body = json.loads(raw.decode('utf-8')) if raw else {}
                except ValueError:
                    body = None
                rec = {
                    'path': self.path,
                    'headers': {k.lower(): v for k, v in self.headers.items()},
                    'body': body,
                }
                with outer.lock:
                    outer.requests.append(rec)

                if self.headers.get('Origin') is not None:
                    self._send_json(403, {'error': 'origin not allowed'})
                    return
                if self.headers.get('X-Board-Token') != outer.expected_token:
                    self._send_json(403, {'error': 'invalid token'})
                    return

                if callable(outer.handler_fn):
                    status, resp_body = outer.handler_fn(self.path, body, self.headers)
                else:
                    status, resp_body = 200, {'ok': True}

                if isinstance(resp_body, bytes):
                    self.send_response(status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(resp_body)))
                    self.end_headers()
                    self.wfile.write(resp_body)
                else:
                    self._send_json(status, resp_body)

            def _send_json(self, status, data):
                encoded = json.dumps(data, ensure_ascii=False).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.url = f'http://127.0.0.1:{self.port}'
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self._thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2.0)


def _unused_loopback_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class TeamArchivePolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.workspace = self.root / 'workspace'
        self.larkai_dir = self.root / 'larkai-data'
        self.data.mkdir(parents=True)
        self.workspace.mkdir(parents=True)
        self.larkai_dir.mkdir(parents=True)
        (self.larkai_dir / 'token').write_text('test-board-token-xyz', encoding='utf-8')
        self.patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
        ]
        for p in self.patches:
            p.start()
        followup_outbox._bump_cache()
        teams._invalidate_cache()
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)

    def tearDown(self):
        self.board.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _register_team_session(self, sid, cfg, *, provider='antigravity', bind_role_id=None):
        now = time.time()
        self.board.sessions[sid] = {
            'session_id': sid,
            'provider': provider,
            'native_session_id': sid,
            'is_team_root': True,
            'title': 'Archive Policy Test',
            'cwd': str(self.workspace),
            'project_name': 'workspace',
            'created_at': now,
            'updated_at': now,
            'last_activity_at': now,
            'status': 'completed',
            'created_by_board': True,
            'observed_by_board': True,
        }
        kwargs = {'data_dir': self.data}
        if bind_role_id:
            kwargs.update(
                baseline_messages=[
                    {'role': 'user', 'text': '历史问题'},
                    {'role': 'assistant', 'phase': 'final_answer', 'text': '历史回复'},
                ],
                bind_role_id=bind_role_id,
                bind_worker_sid=sid,
                bind_provider=provider,
                bind_native_id=sid,
            )
        teams.enable_team_session(sid, cfg, **kwargs)

    # ----- 1. resolve_role_archive_mode & schema normalization ------------------------------------------------

    def test_resolve_role_archive_mode_across_presets_and_overrides(self):
        # Daily-dev preset (dynamic mode)
        daily = teams.validate_team_config(teams.daily_dev_preset())
        daily_by_id = {r['id']: r for r in daily['roles']}
        for r in daily['roles']:
            expected = {'researcher': 'read_only', 'ops': 'read_only', 'qa': 'skip_context'}
            self.assertEqual(r['archive_mode'], expected.get(r['id'], 'auto'))

        self.assertEqual(
            teams.resolve_role_archive_mode(daily, daily_by_id['lead'], is_coordinator=True),
            'coordinator_write',
        )
        self.assertEqual(
            teams.resolve_role_archive_mode(daily, daily_by_id['coder'], is_coordinator=False),
            'read_only',
        )
        self.assertEqual(
            teams.resolve_role_archive_mode(daily, daily_by_id['reviewer'], is_coordinator=False),
            'read_only',
        )
        self.assertEqual(
            teams.resolve_role_archive_mode(daily, daily_by_id['operator'], is_coordinator=False),
            'skip_context',
        )

        # Smart-hub preset (dynamic mode, coordinator = coder)
        presets = {p['id']: teams.validate_team_config(p) for p in teams.default_seed_presets()}
        smart = presets['smart-hub']
        smart_by_id = {r['id']: r for r in smart['roles']}
        self.assertEqual(
            teams.resolve_role_archive_mode(smart, smart_by_id['coder'], is_coordinator=True),
            'coordinator_write',
        )
        for rid in ('designer', 'verifier', 'code-reviewer'):
            self.assertEqual(
                teams.resolve_role_archive_mode(smart, smart_by_id[rid], is_coordinator=False),
                'read_only',
            )

        # Pipeline presets: all non-root stages resolve to read_only (even if is_coordinator=True is passed)
        for pid in ('fast-dev', 'ui-cua-loop', 'arch-full'):
            pipe = presets[pid]
            for r in pipe['roles']:
                self.assertEqual(
                    teams.resolve_role_archive_mode(pipe, r, is_coordinator=False, is_root_worker=False),
                    'read_only',
                )
                self.assertEqual(
                    teams.resolve_role_archive_mode(pipe, r, is_coordinator=True, is_root_worker=False),
                    'read_only',
                )
                # Root worker upgrades to coordinator_write even in pipeline mode
                self.assertEqual(
                    teams.resolve_role_archive_mode(pipe, r, is_coordinator=False, is_root_worker=True),
                    'coordinator_write',
                )

        # Operator heuristics: all _OPERATOR_ROLE_IDS (id or mention) and Chinese names
        for op_id in ('operator', 'browser', 'computer', 'ui_operator', 'runner'):
            self.assertEqual(
                teams.resolve_role_archive_mode(daily, {'id': op_id.upper(), 'mention': 'x', 'name': 'X'}),
                'skip_context',
            )
            self.assertEqual(
                teams.resolve_role_archive_mode(daily, {'id': 'custom', 'mention': op_id, 'name': 'X'}),
                'skip_context',
            )
        for cname in ('桌面操作员', '电脑操作助手', '浏览器操作专家'):
            self.assertEqual(
                teams.resolve_role_archive_mode(daily, {'id': 'c1', 'mention': 'c1', 'name': cname}),
                'skip_context',
            )

        # Explicit override wins over auto heuristics, coordinator, and root_worker
        slot_role = teams.validate_role_spec({
            'id': 'coder',
            'mention': 'coder',
            'name': '编码工程师',
            'host': 'antigravity',
            'archive_mode': 'slot_write',
        })
        self.assertEqual(slot_role['archive_mode'], 'slot_write')
        self.assertEqual(
            teams.resolve_role_archive_mode(presets['fast-dev'], slot_role, is_coordinator=True, is_root_worker=True),
            'slot_write',
        )
        # Invalid archive_mode normalizes to 'auto'
        bad_role = teams.validate_role_spec({
            'id': 'coder',
            'mention': 'coder',
            'name': '编码工程师',
            'host': 'codex',
            'archive_mode': 'bogus_mode',
        })
        self.assertEqual(bad_role['archive_mode'], 'auto')

        # public_session_info preserves archive_mode
        custom_cfg = teams.validate_team_config({
            'id': 'custom-archive',
            'name': '自定义档案策略组',
            'mode': 'dynamic',
            'coordinator_role': 'lead',
            'roles': [
                {'id': 'lead', 'mention': 'lead', 'name': '主控', 'host': 'antigravity'},
                {'id': 'worker', 'mention': 'worker', 'name': '专职写槽', 'host': 'codex', 'archive_mode': 'slot_write'},
            ],
        })
        sid = '10101010-2020-4030-8040-505050505050'
        teams.enable_team_session(sid, custom_cfg, data_dir=self.data)
        pub = teams.public_session_info(sid, data_dir=self.data)
        pub_modes = {r['id']: r['archive_mode'] for r in pub['roles']}
        self.assertEqual(pub_modes, {'lead': 'auto', 'worker': 'slot_write'})

    # ----- 2. build_worker_prompt_with_delta policy tag, constraints & stripping ------------------------------

    def test_build_worker_prompt_emits_policy_tag_constraints_and_strips_cleanly(self):
        daily = teams.validate_team_config(teams.daily_dev_preset())
        by_id = {r['id']: r for r in daily['roles']}
        sid = '20202020-3030-4040-8050-606060606060'
        teams.enable_team_session(sid, daily, data_dir=self.data)

        # (a) Coordinator on non-CLI harness (`auto` / `app`): permits one-time archive binding confirmation
        lead_prompt, _ = teams.build_worker_prompt_with_delta(
            sid,
            daily,
            by_id['lead'],
            '请分析这个性能问题',
            allow_delegation=True,
            harness='app',
            is_coordinator=True,
            is_root_worker=False,
            data_dir=self.data,
        )
        lead_policy = _extract_archive_policy(lead_prompt)
        self.assertEqual(lead_policy, {
            'v': 1,
            'root_session_id': sid,
            'role_id': 'lead',
            'role_mention': 'lead',
            'role_name': '主控架构师',
            'team_mode': 'dynamic',
            'is_coordinator': True,
            'harness': 'app',
            'host': 'antigravity',
            'model': 'gemini-4-neon-xhigh',
            'archive_mode': 'coordinator_write',
        })
        self.assertIn('不进入外部多阶段交付工作流', lead_prompt)
        self.assertIn('用户明确要求使用研发工作流', lead_prompt)
        self.assertIn('允许按工作流策略完成选型、命名确认和建档', lead_prompt)
        self.assertIn('一次性绑定确认', lead_prompt)
        self.assertNotIn('严禁弹窗或调用 request_user_input_async', lead_prompt)
        handoff_prompt, _ = teams.build_worker_prompt_with_delta(
            sid, daily, by_id['lead'], '子任务摘要：使用研发工作流推进。',
            harness='app', is_coordinator=True, user_input=False, data_dir=self.data,
        )
        self.assertIs(_extract_archive_policy(handoff_prompt)['user_input'], False)

        # (b) Coordinator on CLI harness (`cli`): strict non-interactive constraint
        cli_lead_prompt, _ = teams.build_worker_prompt_with_delta(
            sid,
            daily,
            by_id['lead'],
            '请分析这个性能问题',
            harness='cli',
            is_coordinator=True,
            data_dir=self.data,
        )
        cli_policy = _extract_archive_policy(cli_lead_prompt)
        self.assertEqual(cli_policy['harness'], 'cli')
        self.assertEqual(cli_policy['archive_mode'], 'coordinator_write')
        self.assertIn('request_user_input_async', cli_lead_prompt)
        self.assertIn('非交互 CLI 通道', cli_lead_prompt)
        self.assertNotIn('允许按工作流策略完成选型', cli_lead_prompt)

        # (c) Subordinate read_only role (`coder`)
        coder_prompt, _ = teams.build_worker_prompt_with_delta(
            sid,
            daily,
            by_id['coder'],
            '实现接口补丁',
            harness='auto',
            is_coordinator=False,
            data_dir=self.data,
        )
        coder_policy = _extract_archive_policy(coder_prompt)
        self.assertEqual(coder_policy['archive_mode'], 'read_only')
        self.assertFalse(coder_policy['is_coordinator'])
        self.assertIn('request_user_input_async', coder_prompt)
        self.assertIn('read_only', coder_prompt)
        self.assertIn('严禁发起工作流选型', coder_prompt)
        self.assertNotIn('允许按工作流策略完成选型', coder_prompt)
        self.assertIn('自动只读继承', coder_prompt)

        # (d) Operator skip_context role (`operator`)
        op_prompt, _ = teams.build_worker_prompt_with_delta(
            sid,
            daily,
            by_id['operator'],
            '打开浏览器截图',
            harness='app',
            is_coordinator=False,
            data_dir=self.data,
        )
        op_policy = _extract_archive_policy(op_prompt)
        self.assertEqual(op_policy['archive_mode'], 'skip_context')
        self.assertEqual(op_policy['host'], 'codex')
        self.assertEqual(op_policy['model'], 'gpt-6.1-terra')
        self.assertIn('request_user_input_async', op_prompt)
        self.assertIn('skip_context', op_prompt)
        self.assertIn('跳过问题档案注入', op_prompt)

        # (e) Explicit slot_write role
        slot_role = dict(by_id['coder'], archive_mode='slot_write')
        slot_prompt, _ = teams.build_worker_prompt_with_delta(
            sid, daily, slot_role, '写入槽位结论', data_dir=self.data
        )
        self.assertEqual(_extract_archive_policy(slot_prompt)['archive_mode'], 'slot_write')
        self.assertIn('slot_write', slot_prompt)
        self.assertIn('request_user_input_async', slot_prompt)

        # (f) Stripping removes entire `<tower-team-context>` AND any stray `<tower-archive-policy>`
        self.assertEqual(teams.strip_team_envelopes(lead_prompt), '请分析这个性能问题')
        self.assertNotIn('<tower-team-context>', teams.clean_display_reply(lead_prompt))
        self.assertNotIn('<tower-archive-policy>', teams.clean_display_reply(lead_prompt))
        echoed = '前文\n<tower-archive-policy>{"v":1,"archive_mode":"read_only"}</tower-archive-policy>\n正文结论'
        cleaned_echo = teams.clean_display_reply(echoed)
        self.assertNotIn('<tower-archive-policy>', cleaned_echo)
        self.assertIn('正文结论', cleaned_echo)

    # ----- 3. Live HTTP mock server: /api/sessions/delegation + L4 security warning -------------------------

    def test_live_delegation_bridge_and_l4_blocked_ledger_warning(self):
        def handle_req(path, body, headers):
            if path == '/api/sessions/delegation' and body.get('role_id') == 'reviewer':
                return 200, {
                    'ok': True,
                    'l4_blocked': True,
                    'blocked_reason': 'model gpt-6.2-sol is not approved for L4 sensitivity',
                }
            return 200, {'ok': True, 'l4_blocked': False}

        server = _MockLarkAIServer(handler_fn=handle_req)
        try:
            daily = json.loads(json.dumps(teams.daily_dev_preset()))
            # Keep the reviewer's legacy host to exercise the modeled L4 denial
            # independently of the default preset's model and the cold gate.
            reviewer = next(r for r in daily['roles'] if r['id'] == 'reviewer')
            reviewer.update(host='codex', model='gpt-6.2-sol', harness='cli', enabled=True)
            daily['final_gate']['enabled'] = False
            sid = '30303030-4040-4050-8060-707070707070'
            self._register_team_session(sid, daily, provider='antigravity', bind_role_id='lead')

            seen_policies = {}
            lead_turns = {'n': 0}

            def fake_executor(role, full_prompt, instruction_text):
                seen_policies.setdefault(role['id'], []).append(_extract_archive_policy(full_prompt))
                if role['id'] == 'lead':
                    lead_turns['n'] += 1
                    if lead_turns['n'] == 1:
                        return (
                            '拆解并派单给编码、审查与操作员：\n'
                            '<tower-delegate to="coder">实现核心补丁</tower-delegate>\n'
                            '<tower-delegate to="reviewer">独立只读代码审查</tower-delegate>\n'
                            '<tower-delegate to="operator">实机打开页面截图</tower-delegate>',
                            sid,
                        )
                    return ('已完成全部汇总与验收！', sid)
                if role['id'] == 'coder':
                    return ('补丁已完成并自测通过', '30303030-4040-4050-8060-000000000001')
                if role['id'] == 'reviewer':
                    return ('仅基于工作区代码审查：未发现阻塞问题', '30303030-4040-4050-8060-000000000002')
                if role['id'] == 'operator':
                    return ('已保存截图到 .ui-audit/check.png', '30303030-4040-4050-8060-000000000003')
                return ('ok', '30303030-4040-4050-8060-000000000009')

            env_patch = {
                'LARKAI_BACKEND_URL': server.url,
                'LARKAI_DATA_DIR': str(self.larkai_dir),
            }
            with patch.dict(os.environ, env_patch, clear=False):
                team_orchestrator.start_team_turn(
                    self.board, sid, prompt='修复 L4 资产页面的权限展示', worker_executor=fake_executor
                )
                self.assertTrue(_wait_until(
                    lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
                    and not team_orchestrator.is_team_run_active(sid)
                ))

            # Verify embedded <tower-archive-policy> modes on prompts
            self.assertEqual(seen_policies['lead'][0]['archive_mode'], 'coordinator_write')
            self.assertTrue(seen_policies['lead'][0]['is_coordinator'])
            self.assertEqual(seen_policies['coder'][0]['archive_mode'], 'read_only')
            self.assertEqual(seen_policies['reviewer'][0]['archive_mode'], 'read_only')
            self.assertEqual(seen_policies['operator'][0]['archive_mode'], 'skip_context')

            # Verify HTTP calls to /api/sessions/delegation and ZERO calls to /api/sessions/delegation-summary (dynamic mode!)
            delegation_reqs = [r for r in server.requests if r['path'] == '/api/sessions/delegation']
            summary_reqs = [r for r in server.requests if r['path'] == '/api/sessions/delegation-summary']
            self.assertEqual(len(summary_reqs), 0)
            self.assertGreaterEqual(len(delegation_reqs), 4)

            for req in delegation_reqs:
                self.assertEqual(req['headers'].get('x-board-token'), 'test-board-token-xyz')
                self.assertEqual(req['headers'].get('host'), f'127.0.0.1:{server.port}')
                self.assertNotIn('origin', req['headers'])
                self.assertEqual(req['body']['root_session_id'], sid)
                self.assertEqual(req['body']['team_mode'], 'dynamic')
                self.assertEqual(req['body']['workspace'], str(self.workspace))

            by_role = {r['body']['role_id']: r['body'] for r in delegation_reqs}
            self.assertEqual(by_role['lead']['archive_mode'], 'coordinator_write')
            self.assertEqual(by_role['lead']['worker_session_id'], sid)
            self.assertEqual(by_role['coder']['archive_mode'], 'read_only')
            self.assertEqual(by_role['coder']['worker_session_id'], '30303030-4040-4050-8060-000000000001')
            self.assertEqual(by_role['reviewer']['archive_mode'], 'read_only')
            self.assertEqual(by_role['reviewer']['host'], 'codex')
            self.assertEqual(by_role['reviewer']['model'], 'gpt-6.2-sol')
            self.assertEqual(by_role['reviewer']['harness'], 'cli')
            self.assertEqual(by_role['operator']['archive_mode'], 'skip_context')
            self.assertEqual(by_role['operator']['model'], 'gpt-6.1-terra')

            # Verify visible L4 security warning entry in team_ledger AND read_transcript!
            ledger = teams.list_ledger_entries(sid, data_dir=self.data)
            sys_entries = [e for e in ledger if e['entry_kind'] == 'system']
            self.assertEqual(len(sys_entries), 1)
            self.assertEqual(sys_entries[0]['role_id'], 'reviewer')
            self.assertIn('L4', sys_entries[0]['text'])
            self.assertIn('@reviewer', sys_entries[0]['text'])
            self.assertIn('代码审查官', sys_entries[0]['text'])
            self.assertIn('gpt-6.2-sol', sys_entries[0]['text'])
            self.assertTrue(sys_entries[0]['meta'].get('l4_blocked'))

            tr = read_transcript(self.board, sid)
            tr_sys = [m for m in tr['messages'] if (m.get('team_meta') or {}).get('kind') == 'system']
            self.assertEqual(len(tr_sys), 1)
            self.assertIn('L4', tr_sys[0]['text'])
            for m in tr['messages']:
                self.assertNotIn('<tower-archive-policy>', m.get('text') or '')
                self.assertNotIn('<tower-team-context>', m.get('text') or '')
        finally:
            server.close()

    # ----- 4. Pipeline mode single summary vs checkpoint pause vs dynamic mode ------------------------------

    def test_pipeline_completion_posts_single_consolidated_summary(self):
        server = _MockLarkAIServer()
        try:
            cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'arch-full')
            sid = '40404040-5050-4060-8070-808080808080'
            self._register_team_session(sid, cfg, provider='claude')

            step_counter = {'n': 0}

            def fake_executor(role, full_prompt, instruction_text):
                step_counter['n'] += 1
                policy = _extract_archive_policy(full_prompt)
                self.assertEqual(policy['team_mode'], 'pipeline')
                self.assertEqual(policy['archive_mode'], 'read_only')
                self.assertFalse(policy['is_coordinator'])
                wsid = f"40404040-5050-4060-8070-{step_counter['n']:012d}"
                if role['id'] == 'planner':
                    return ('架构方案：拆分索引构建与查询路径', wsid)
                if role['id'] == 'plan-reviewer':
                    return ('方案评审通过 <tower-verdict status="PASS">清晰无隐患</tower-verdict>', wsid)
                if role['id'] == 'coder':
                    return ('已完成代码改造与单测补充', wsid)
                if role['id'] == 'code-reviewer':
                    return ('全部 Diff 与单测核验通过 <tower-verdict status="PASS">可合并上线</tower-verdict>', wsid)
                return ('done', wsid)

            env_patch = {
                'LARKAI_BACKEND_URL': server.url,
                'LARKAI_DATA_DIR': str(self.larkai_dir),
            }
            with patch.dict(os.environ, env_patch, clear=False):
                # Phase 1: pauses at plan-reviewer checkpoint -> MUST NOT post delegation-summary yet!
                team_orchestrator.start_team_turn(
                    self.board, sid, prompt='重构检索索引构建管道', worker_executor=fake_executor
                )
                self.assertTrue(_wait_until(
                    lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'paused_checkpoint'
                    and not team_orchestrator.is_team_run_active(sid)
                ))
                summary_before_resume = [r for r in server.requests if r['path'] == '/api/sessions/delegation-summary']
                self.assertEqual(len(summary_before_resume), 0)

                # Phase 2: resume checkpoint -> completes pipeline -> MUST post EXACTLY ONE delegation-summary!
                req_id = team_orchestrator.start_team_turn(
                    self.board, sid, prompt='', resume_checkpoint=True, worker_executor=fake_executor
                )
                self.assertTrue(_wait_until(
                    lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
                    and not team_orchestrator.is_team_run_active(sid)
                ))

            summary_reqs = [r for r in server.requests if r['path'] == '/api/sessions/delegation-summary']
            self.assertEqual(len(summary_reqs), 1)
            body = summary_reqs[0]['body']
            self.assertEqual(body['root_session_id'], sid)
            self.assertEqual(body['turn_id'], req_id)
            self.assertEqual(body['prompt'], '重构检索索引构建管道')
            self.assertIn('全部 Diff 与单测核验通过', body['answer'])
            self.assertNotIn('<tower-verdict', body['answer'])
            self.assertEqual(body['workspace'], str(self.workspace))
        finally:
            server.close()

    # ----- 5. Fail-open resilience & security boundaries ----------------------------------------------------

    def test_fail_open_when_backend_unreachable_missing_token_disabled_or_error(self):
        # (a) Unreachable loopback port -> orchestration finishes cleanly & fast with zero errors
        dead_port = _unused_loopback_port()
        cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'fast-dev')
        sid = '50505050-6060-4070-8080-909090909090'
        self._register_team_session(sid, cfg, provider='antigravity')

        def fake_fast_exec(role, full_prompt, instruction_text):
            wsid = f"50505050-6060-4070-8080-{1 if role['id'] == 'coder' else 2:012d}"
            if role['id'] == 'coder':
                return ('已修复空指针异常', wsid)
            return ('代码审查通过 <tower-verdict status="PASS">无回归</tower-verdict>', wsid)

        started = time.monotonic()
        with patch.dict(os.environ, {
            'LARKAI_BACKEND_URL': f'http://127.0.0.1:{dead_port}',
            'LARKAI_DATA_DIR': str(self.larkai_dir),
        }, clear=False):
            team_orchestrator.start_team_turn(
                self.board, sid, prompt='修复空指针', worker_executor=fake_fast_exec
            )
            self.assertTrue(_wait_until(
                lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
                and not team_orchestrator.is_team_run_active(sid)
            ))
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)
        pub = teams.public_session_info(sid, data_dir=self.data)
        self.assertIsNone(pub['last_error'])

        # (b) Missing token file -> immediate no-op (0 requests sent)
        missing_dir = self.root / 'no-such-larkai-dir'
        server = _MockLarkAIServer()
        try:
            with patch.dict(os.environ, {
                'LARKAI_BACKEND_URL': server.url,
                'LARKAI_DATA_DIR': str(missing_dir),
            }, clear=False):
                self.assertIsNone(archive_bridge._read_token())
                self.assertIsNone(archive_bridge.notify_worker_delegation(
                    'w1', root_session_id='r1', role_spec={'id': 'coder'}, archive_mode='read_only',
                ))
                self.assertIsNone(archive_bridge.notify_pipeline_summary(
                    'r1', turn_id='t1', prompt='p', answer='a',
                ))
            self.assertEqual(len(server.requests), 0)

            # (c) LARKAI_BRIDGE_DISABLED=true -> immediate no-op (0 requests sent)
            with patch.dict(os.environ, {
                'LARKAI_BACKEND_URL': server.url,
                'LARKAI_DATA_DIR': str(self.larkai_dir),
                'LARKAI_BRIDGE_DISABLED': 'true',
            }, clear=False):
                self.assertIsNone(archive_bridge.notify_worker_delegation(
                    'w1', root_session_id='r1', role_spec={'id': 'coder'}, archive_mode='read_only',
                ))
            self.assertEqual(len(server.requests), 0)

            # (d) Non-loopback URL -> refuses to send local auth token
            with patch.dict(os.environ, {
                'LARKAI_BACKEND_URL': 'http://example.com:50541',
                'LARKAI_DATA_DIR': str(self.larkai_dir),
            }, clear=False):
                self.assertIsNone(archive_bridge._post_json('/api/sessions/delegation', {'a': 1}))
        finally:
            server.close()

        # (e) Backend returns HTTP 500 or invalid JSON -> fail-open returns None
        err_server = _MockLarkAIServer(handler_fn=lambda path, body, headers: (500, b'not-json'))
        try:
            with patch.dict(os.environ, {
                'LARKAI_BACKEND_URL': err_server.url,
                'LARKAI_DATA_DIR': str(self.larkai_dir),
            }, clear=False):
                self.assertIsNone(archive_bridge.notify_worker_delegation(
                    'w1', root_session_id='r1', role_spec={'id': 'coder'}, archive_mode='read_only',
                ))
        finally:
            err_server.close()

        # (f) Slow backend exceeding timeout -> fail-open returns None promptly
        def slow_handler(path, body, headers):
            time.sleep(0.35)
            return 200, {'ok': True}

        slow_server = _MockLarkAIServer(handler_fn=slow_handler)
        try:
            with patch.dict(os.environ, {
                'LARKAI_BACKEND_URL': slow_server.url,
                'LARKAI_DATA_DIR': str(self.larkai_dir),
            }, clear=False):
                t0 = time.monotonic()
                res = archive_bridge.notify_worker_delegation(
                    'w1', root_session_id='r1', role_spec={'id': 'coder'}, archive_mode='read_only', timeout=0.1,
                )
                self.assertIsNone(res)
                self.assertLess(time.monotonic() - t0, 0.3)
        finally:
            slow_server.close()

        # (g) worker_executor without LARKAI_BACKEND_URL does NOT leak real localhost HTTP calls
        sid_iso = '60606060-7070-4080-8090-a0a0a0a0a0a0'
        self._register_team_session(sid_iso, cfg, provider='antigravity')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('LARKAI_BACKEND_URL', None)
            with patch.object(archive_bridge, '_post_json') as mock_post:
                team_orchestrator.start_team_turn(
                    self.board, sid_iso, prompt='隔离测试', worker_executor=fake_fast_exec
                )
                self.assertTrue(_wait_until(
                    lambda: (teams.public_session_info(sid_iso, data_dir=self.data) or {}).get('status') == 'idle'
                    and not team_orchestrator.is_team_run_active(sid_iso)
                ))
                mock_post.assert_not_called()

    def test_real_launcher_path_notifies_delegation_with_actual_harness_and_root_worker(self):
        """Real orchestrator branch (`worker_executor=None`): upgraded root worker notifies with `coordinator_write` + `app`."""
        server = _MockLarkAIServer()
        try:
            sid = '70707070-8080-4090-80a0-b0b0b0b0b0b0'
            codex_wsid = '70707070-8080-4090-80a0-000000000002'
            cfg = next(p for p in teams.default_seed_presets() if p['id'] == 'fast-dev')
            self._register_team_session(sid, cfg, provider='antigravity', bind_role_id='coder')
            self.board.sessions[sid]['endpoint'] = 'antigravity_app'

            raw_transcripts = {
                sid: [
                    {'role': 'user', 'text': '历史问题'},
                    {'role': 'assistant', 'phase': 'final_answer', 'text': '历史回复'},
                ],
                codex_wsid: [],
            }
            captured_prompts = {}

            def fake_read_raw(board, session_id):
                return {'messages': list(raw_transcripts.get(session_id, []))}

            def fake_agy_dispatch(board, worker_sid, spec):
                captured_prompts['coder'] = spec['raw_prompt']
                with board.lock:
                    board.followups[worker_sid] = {
                        'provider': 'antigravity',
                        'transport': 'app_sidecar',
                        'status': 'running',
                        'updated_at': time.time(),
                        'client_request_id': spec['request_id'],
                    }

                def _done():
                    time.sleep(0.04)
                    raw_transcripts[worker_sid].append({'role': 'user', 'text': spec['clean_prompt']})
                    raw_transcripts[worker_sid].append({'role': 'assistant', 'phase': 'final_answer', 'text': '已完成核心重构'})
                    board.update_followup(worker_sid, status='completed')

                threading.Thread(target=_done, daemon=True).start()

            class FakeBridge:
                def __init__(self, thread_id, prompt, on_change, log_path, **kwargs):
                    captured_prompts['code-reviewer'] = prompt
                    self.task_id = codex_wsid
                    self.thread_ready = threading.Event()
                    self.proceed = threading.Event()
                    self.start_error = None
                    self.latest_agent_text = ''
                    self._on_change = on_change

                def start(self):
                    self.thread_ready.set()

                    def _done():
                        self.proceed.wait(timeout=3.0)
                        time.sleep(0.04)
                        reply = '审查通过 <tower-verdict status="PASS">无缺陷</tower-verdict>'
                        self.latest_agent_text = reply
                        raw_transcripts[codex_wsid].append({'role': 'assistant', 'phase': 'final_answer', 'text': reply})
                        self._on_change(self.task_id, status='completed')

                    threading.Thread(target=_done, daemon=True).start()

            with patch.dict(os.environ, {
                'LARKAI_BACKEND_URL': server.url,
                'LARKAI_DATA_DIR': str(self.larkai_dir),
            }, clear=False), \
                 patch.object(team_orchestrator, 'read_raw_host_transcript', side_effect=fake_read_raw), \
                 patch.object(team_orchestrator, 'direct_bridge_available', return_value=True), \
                 patch.object(team_orchestrator, 'dispatch_antigravity_sidecar_followup', side_effect=fake_agy_dispatch), \
                 patch.object(team_orchestrator, 'codex_project_for', return_value='proj-test'), \
                 patch.object(self.board, 'available_models', return_value=[]), \
                 patch.object(team_orchestrator, 'AppServerBridge', FakeBridge):
                team_orchestrator.start_team_turn(self.board, sid, prompt='真实路径端到端验证')
                self.assertTrue(_wait_until(
                    lambda: (teams.public_session_info(sid, data_dir=self.data) or {}).get('status') == 'idle'
                    and not team_orchestrator.is_team_run_active(sid)
                ))

            # Upgraded root coder got coordinator_write; child code-reviewer got read_only
            self.assertEqual(_extract_archive_policy(captured_prompts['coder'])['archive_mode'], 'coordinator_write')
            self.assertEqual(_extract_archive_policy(captured_prompts['code-reviewer'])['archive_mode'], 'read_only')

            delegations = [r['body'] for r in server.requests if r['path'] == '/api/sessions/delegation']
            summaries = [r['body'] for r in server.requests if r['path'] == '/api/sessions/delegation-summary']
            self.assertEqual(len(delegations), 2)
            self.assertEqual(delegations[0]['worker_session_id'], sid)
            self.assertEqual(delegations[0]['archive_mode'], 'coordinator_write')
            self.assertEqual(delegations[0]['harness'], 'app')
            self.assertEqual(delegations[1]['worker_session_id'], codex_wsid)
            self.assertEqual(delegations[1]['archive_mode'], 'read_only')
            self.assertEqual(delegations[1]['harness'], 'cli')
            self.assertEqual(len(summaries), 1)
            self.assertIn('审查通过', summaries[0]['answer'])
        finally:
            server.close()


if __name__ == '__main__':
    unittest.main()
