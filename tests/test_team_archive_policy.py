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
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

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


def _write_extension(directory, extension_id, backend_url, token_file, /, **fields):
    directory.mkdir(parents=True, exist_ok=True)
    manifest = directory / f'{extension_id}.json'
    manifest.write_text(json.dumps({
        'v': 1, 'id': extension_id, 'name': extension_id, 'backend_url': backend_url,
        'token_file': str(token_file), 'capabilities': ['hook_policy'], **fields,
    }), encoding='utf-8')
    return manifest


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
            patch.dict(os.environ, {'TOWER_HOOK_EXTENSIONS_DIR': str(self.root / 'extensions'),
                                    'LARKAI_BRIDGE_DISABLED': '0'}),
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

    def test_structured_worker_binding_dimensions(self):
        for key, expected in (
            (None, ()), ('2-2', ()), ('2-2###', ()), ('2-2#codex:aiden_gw:', ()),
            ('3-1#aiden', ()), ('2-2#research#codex:aiden_gw:', ('research',)),
            ('2-2#review#aiden-light', ('review', 'aiden-light')),
            ('3-1#codex:provider:profile#code#aiden', ('code',)),
            ('3-1#codex-fallback', ('codex-fallback',)),
        ):
            with self.subTest(key=key):
                self.assertEqual(teams.role_key_subslot_tokens(key), expected)
                self.assertEqual(teams.has_delegated_subslot(key), bool(expected))
        for part in ('aiden', 'codex:', 'codex:aiden_gw:'):
            self.assertTrue(teams.is_channel_bucket_suffix(part))
        for part in (None, '', 'aiden-light', 'codex-fallback', 'research'):
            self.assertFalse(teams.is_channel_bucket_suffix(part))

    def test_codex_execution_notifies_once_before_launch_and_supports_legacy_mocks(self):
        sid = '12345678-1234-4234-8234-123456789abc'
        worker_sid = '22345678-1234-4234-8234-123456789abc'
        cfg = teams.tiered_dev_preset()
        role = dict(next(r for r in cfg['roles'] if r['id'] == '2-2'),
                    host='codex', harness='cli', model='')
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        self.board.sessions[sid] = {'provider': 'codex', 'cwd': ''}
        for supports_callback in (True, False):
            with self.subTest(supports_callback=supports_callback):
                # Fresh worker on each attempt, never reuse a prior mocked binding.
                order = []
                def launch(*args, on_before_turn_start=None, **kwargs):
                    if on_before_turn_start:
                        on_before_turn_start(worker_sid, 'cli')
                    order.append('turn')
                    return worker_sid, 0, 'cli'

                def legacy_launch(board, root_sid, role, cwd, full_prompt, clean_prompt,
                                  images, existing, *, harness_override=None, codex_options=None,
                                  binding_role_id=None, dispatch_intent=None):
                    order.append('turn')
                    return worker_sid, 0, 'cli'

                with (
                    patch.object(team_orchestrator, '_probe_local_control_plane_ready', return_value=True),
                    patch.object(team_orchestrator, '_launch_or_resume_codex_worker',
                                 new=launch if supports_callback else legacy_launch),
                    patch.object(team_orchestrator, '_notify_role_delegation',
                                 side_effect=lambda *a, **k: order.append('notify')) as notify,
                    patch.object(team_orchestrator, '_await_worker_reply', side_effect=InterruptedError('test stop')),
                    patch.object(team_orchestrator, '_record_worker_hook_diagnostics'),
                    patch.object(team_orchestrator, '_is_codex_cli_available', return_value=True),
                    patch.object(team_orchestrator, '_resolve_codex_bucket_binding',
                                 return_value='2-2#codex:test:' + str(supports_callback)),
                    self.assertRaises(InterruptedError),
                ):
                    team_orchestrator._execute_role_attempt(
                        self.board, sid, cfg, role, 'task', dynamic_controller=True,
                        codex_options=(None, None), harness_override='cli')
                notify.assert_called_once()
                self.assertEqual(order, ['notify', 'turn'] if supports_callback else ['turn', 'notify'])

    def test_new_codex_worker_notifies_after_binding_before_first_turn(self):
        worker_sid = '12345678-1234-4234-8234-123456789abc'
        role = {'id': 'lead', 'name': 'Lead', 'mention': 'lead', 'host': 'codex', 'harness': 'cli'}
        for harness in ('cli', 'app'):
            with self.subTest(harness=harness):
                order = []
                bridge = Mock(task_id=worker_sid, start_error=None)
                bridge.start.side_effect = lambda: order.append('start')
                bridge.proceed.set.side_effect = lambda: order.append('proceed')
                board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={},
                                        rollout_paths={}, update_followup=Mock())
                with (
                    patch.object(team_orchestrator, 'AppServerBridge', return_value=bridge),
                    patch.object(team_orchestrator, 'AppNativeBridge', return_value=bridge),
                    patch.object(team_orchestrator.app_server_bridge, 'wait_for_bridge_thread_ready', return_value=True),
                    patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, None, None)),
                    patch.object(team_orchestrator, 'codex_app_runs_unattended', return_value=True),
                    patch.object(team_orchestrator, 'start_named_thread', return_value={'id': worker_sid}),
                    patch.object(team_orchestrator, 'board_permissions'),
                    patch.object(team_orchestrator, 'board_approvals'),
                    patch.object(team_orchestrator.teams, 'bind_worker_session', side_effect=lambda *a, **k: order.append('bind')),
                    patch.object(team_orchestrator, 'register_followup_intent', side_effect=lambda *a, **k: order.append('intent')),
                ):
                    sid, _, actual = team_orchestrator._launch_or_resume_codex_worker(
                        board, 'root', role, '', 'task', 'task', [], None, harness_override=harness,
                        on_before_turn_start=lambda sid, h: order.append(('notify', sid, h)))
                self.assertEqual((sid, actual), (worker_sid, harness))
                expected = ['bind', 'intent', ('notify', worker_sid, harness), 'start'] if harness == 'app' else [
                    'start', 'bind', 'intent', ('notify', worker_sid, harness), 'proceed']
                self.assertEqual(order, expected)

    def test_extension_discovery_merges_directories_by_id_then_sorts_by_priority(self):
        preferred = self.root / 'Library/Application Support/Tower/extensions'
        secondary = self.root / '.codex/session-board-ui/extensions'
        token = self.larkai_dir / 'token'
        base = 'http://127.0.0.1:41000'
        _write_extension(preferred, 'shared', base, token, priority=40, events=['Stop'])
        _write_extension(secondary, 'shared', 'http://localhost:41001', token, priority=1)
        _write_extension(preferred, 'masked', base, token, enabled=False)
        _write_extension(secondary, 'masked', base, token, priority=5)
        _write_extension(secondary, 'alpha', 'http://[::1]:41002', token, priority=40)
        _write_extension(secondary, 'last', base, token)
        (preferred / 'broken.json').write_text('{')
        for index, (url, fields) in enumerate((
            ('http://example.invalid', {}), ('http://@127.0.0.1:41000', {}),
            ('http://127.0.0.1:bad', {}), (base, {'v': True}), (base, {'priority': False}),
            (base, {'policy_path': '//example.invalid/'}), (base, {'events': 'Stop'}),
            (base, {'token_file': str(self.root)}), (base, {'token_file': str(self.root / 'missing')}),
        )):
            _write_extension(preferred, f'invalid-{index}', url, token, **fields)

        with patch.dict(os.environ), patch.object(Path, 'home', return_value=self.root):
            os.environ.pop('TOWER_HOOK_EXTENSIONS_DIR')
            self.assertEqual(archive_bridge._extension_dirs(), [preferred, secondary])
            extensions = archive_bridge.hook_extensions()
        self.assertEqual([ext.id for ext in extensions], ['alpha', 'shared', 'last'])
        shared = extensions[1]
        self.assertEqual(shared.backend_url, base)
        self.assertTrue(shared.handles('Stop'))
        self.assertFalse(shared.handles('PreToolUse'))

        with patch.dict(os.environ, {'TOWER_HOOK_EXTENSIONS_DIR': os.pathsep.join(map(str, [secondary, preferred]))}):
            extensions = archive_bridge.hook_extensions()
        self.assertEqual([ext.id for ext in extensions], ['shared', 'masked', 'alpha', 'last'])
        self.assertEqual(extensions[0].backend_url, 'http://localhost:41001')

    def test_empty_or_disabled_registry_uses_legacy_endpoint(self):
        override = Path(os.environ['TOWER_HOOK_EXTENSIONS_DIR'])
        with patch.dict(os.environ, {'LARKAI_BACKEND_URL': 'http://127.0.0.1:41000',
                                     'LARKAI_DATA_DIR': str(self.larkai_dir)}):
            for state in ('missing', 'empty', 'disabled'):
                with self.subTest(state=state):
                    if state == 'empty':
                        override.mkdir()
                    if state == 'disabled':
                        _write_extension(override, 'disabled', 'http://localhost:41001',
                                         self.larkai_dir / 'token', enabled=False)
                    ext, = archive_bridge.hook_extensions()
                    self.assertIsNone(ext.id)
                    self.assertEqual(ext.backend_url, 'http://127.0.0.1:41000')
                    self.assertEqual(ext.read_token(), 'test-board-token-xyz')
                    self.assertEqual(ext.capabilities, {'hook_policy', 'archive_bridge'})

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
            expected = {'researcher': 'read_only', 'ops': 'read_only', 'qa': 'read_only'}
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
            'read_only',
        )
        self.assertEqual(
            teams.resolve_role_archive_mode(daily, daily_by_id['qa'], is_coordinator=False),
            'read_only',
        )

        # Smart-hub preset (dynamic mode, coordinator = coder)
        presets = {p['id']: teams.validate_team_config(p) for p in teams.legacy_seed_presets()}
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

        # Single-writer, multi-reader: operator/runner/Chinese operator names default to read_only
        for op_id in ('operator', 'browser', 'computer', 'ui_operator', 'runner'):
            self.assertEqual(
                teams.resolve_role_archive_mode(daily, {'id': op_id.upper(), 'mention': 'x', 'name': 'X'}),
                'read_only',
            )
            self.assertEqual(
                teams.resolve_role_archive_mode(daily, {'id': 'custom', 'mention': op_id, 'name': 'X'}),
                'read_only',
            )
        for cname in ('桌面操作员', '电脑操作助手', '浏览器操作专家'):
            self.assertEqual(
                teams.resolve_role_archive_mode(daily, {'id': 'c1', 'mention': 'c1', 'name': cname}),
                'read_only',
            )

        # Explicit archive_mode='skip_context' override is still honored over default/coordinator/root_worker
        skip_role = teams.validate_role_spec({
            'id': 'operator',
            'mention': 'operator',
            'name': '电脑操作员',
            'host': 'codex',
            'archive_mode': 'skip_context',
        })
        self.assertEqual(skip_role['archive_mode'], 'skip_context')
        self.assertEqual(
            teams.resolve_role_archive_mode(daily, skip_role, is_coordinator=False),
            'skip_context',
        )
        self.assertEqual(
            teams.resolve_role_archive_mode(daily, skip_role, is_coordinator=True, is_root_worker=True),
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

        # (d) Default operator role (`operator`) now inherits read_only; explicit skip_context override still works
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
        self.assertEqual(op_policy['archive_mode'], 'read_only')
        self.assertEqual(op_policy['host'], 'codex')
        self.assertEqual(op_policy['model'], 'gpt-6.1-terra')
        self.assertIn('request_user_input_async', op_prompt)
        self.assertIn('read_only', op_prompt)
        self.assertIn('自动只读继承', op_prompt)

        skip_op = dict(by_id['operator'], archive_mode='skip_context')
        skip_prompt, _ = teams.build_worker_prompt_with_delta(
            sid,
            daily,
            skip_op,
            '跳过档案截图',
            harness='app',
            is_coordinator=False,
            data_dir=self.data,
        )
        skip_policy = _extract_archive_policy(skip_prompt)
        self.assertEqual(skip_policy['archive_mode'], 'skip_context')
        self.assertIn('skip_context', skip_prompt)
        self.assertIn('跳过问题档案注入', skip_prompt)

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
            if path == '/api/hooks/policy':
                return 200, {'ok': True, 'output': {}}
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
            self.assertEqual(seen_policies['operator'][0]['archive_mode'], 'read_only')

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
            self.assertEqual(by_role['operator']['archive_mode'], 'read_only')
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
            cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'arch-full')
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
        cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'fast-dev')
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

    def test_text_delegation_preflights_before_dispatch(self):
        for index, (scenario, pre_dispatch) in enumerate((
            ('context', ['check', 'probe', 'lead']),
            ('block', ['check', 'probe', 'lead']),
            ('stop_reason', ['check', 'probe', 'lead']),
            ('settled', ['check']),
            ('no_bridge', []),
            ('empty_probe', ['check', 'probe']),
            ('failed_probe', ['check', 'probe']),
        ), start=1):
            with self.subTest(scenario=scenario):
                sid = f'70707070-8080-4090-80a0-{index:012x}'
                lead_sid = f'70707070-8080-4090-80a1-{index:012x}'
                child_sid = f'70707070-8080-4090-80a2-{index:012x}'
                cfg = teams.daily_dev_preset()
                cfg.update(max_hops=1, final_gate={'enabled': False})
                cfg['roles'] = [r for r in cfg['roles'] if r['id'] in {'lead', 'researcher'}]
                cfg['roles'][0].update(host='antigravity', harness='cli', model='gemini-4-neon-high')
                cfg = teams.validate_team_config(cfg)
                self._register_team_session(sid, cfg)
                events = []

                def executor(role, full_prompt, instruction):
                    events.append(role['id'])
                    if role['id'] == 'researcher':
                        return '调研完成', child_sid
                    if 'researcher' in events:
                        return '已完成', lead_sid
                    if 'probe' in events and scenario in {'context', 'block', 'stop_reason'}:
                        self.assertEqual(_extract_archive_policy(full_prompt)['harness'], 'app')
                        self.assertIn('需要确认绑定到现有档案', instruction)
                        self.assertIn('结构化提问工具', instruction)
                        self.assertIn('@researcher：检查日志', instruction)
                        self.assertFalse(any(e['entry_kind'] == 'handoff' for e in teams.list_ledger_entries(sid)))
                    return '<tower-delegate to="researcher">检查日志</tower-delegate>', lead_sid

                def needs_preflight(*args, **kwargs):
                    events.append('check')
                    return scenario != 'settled'

                def probe_policy(*args, **kwargs):
                    events.append('probe')
                    if scenario == 'failed_probe':
                        raise TimeoutError('入口策略补查超时')
                    return ({scenario: '需要确认绑定到现有档案'}
                            if scenario in {'context', 'block', 'stop_reason'} else {})

                with patch.dict(os.environ, {'LARKAI_BACKEND_URL': '' if scenario == 'no_bridge' else 'http://127.0.0.1'}), \
                     patch.object(archive_bridge, 'notify_worker_delegation'), \
                     patch.object(team_orchestrator.hook_bridge, 'needs_entry_policy_preflight',
                                  side_effect=needs_preflight, create=True) as needs, \
                     patch.object(team_orchestrator.hook_bridge, 'probe_entry_policy',
                                  side_effect=probe_policy, create=True) as probe:
                    outcome = team_orchestrator._run_dynamic_flow(
                        self.board, sid, cfg, cfg['roles'][0], '开始调研', user_goal='分析日志',
                        turn_user_text='开始调研', harness_override='app', worker_executor=executor,
                    )

                self.assertEqual(outcome, 'completed')
                self.assertEqual(events, ['lead', *pre_dispatch, 'researcher', 'lead'])
                self.assertEqual(teams.get_team_session(sid)['state']['hop_count'], 1)
                self.assertEqual(sum(
                    e['entry_kind'] == 'handoff' and e['role_id'] == 'lead'
                    for e in teams.list_ledger_entries(sid)
                ), 1)
                if 'check' in pre_dispatch:
                    needs.assert_called_once_with(self.board, 'antigravity', lead_sid, root_session_id=sid)
                else:
                    needs.assert_not_called()
                if 'probe' in pre_dispatch:
                    probe.assert_called_once_with(
                        self.board, provider='antigravity', session_id=lead_sid, root_session_id=sid,
                        role_id='lead', cwd=str(self.workspace), prompt='开始调研', archive_mode='coordinator_write',
                        is_coordinator=True, model='gemini-4-neon-high',
                    )
                else:
                    probe.assert_not_called()

    def test_direct_answer_preflights_before_closing_reply(self):
        for index, (scenario, probe_reply, expect_bounce) in enumerate((
            ('binding_context', {'context': '这是新会话的首条消息，请让用户选择绑定哪份问题档案。'}, True),
            ('block', {'block': '请先完成问题档案绑定选择'}, True),
            ('trivial_session_id', {'context': '当前 claude 原对话的正式会话 ID：abc-123。'}, False),
            ('settled', {}, False),
            ('empty_probe', {}, False),
        ), start=1):
            with self.subTest(scenario=scenario):
                sid = f'71717171-8181-4191-81a1-{index:012x}'
                worker_sid = f'71717171-8181-4191-81a2-{index:012x}'
                cfg = teams.daily_dev_preset()
                cfg.update(max_hops=1, final_gate={'enabled': False})
                cfg['roles'] = [r for r in cfg['roles'] if r['id'] in {'lead', 'researcher'}]
                cfg['roles'][0].update(host='codex', harness='cli', model='aiden_gw/gemini-4-neon')
                cfg = teams.validate_team_config(cfg)
                self._register_team_session(sid, cfg)
                events = []

                def executor(role, full_prompt, instruction):
                    events.append(role['id'])
                    if len(events) == 1:
                        return '首次直答草稿', worker_sid
                    self.assertIn('结单前补取到以下问题档案上下文', instruction)
                    self.assertIn('结构化提问工具', instruction)
                    # Premature draft reply must not have been committed before archive confirmation bounce.
                    self.assertEqual([e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'role_reply'], [])
                    return '已完成档案绑定并交付最终答复', worker_sid

                def needs_preflight(*args, **kwargs):
                    events.append('check')
                    return scenario != 'settled'

                def probe_policy(*args, **kwargs):
                    events.append('probe')
                    return probe_reply

                with patch.dict(os.environ, {'LARKAI_BACKEND_URL': 'http://127.0.0.1'}), \
                     patch.object(archive_bridge, 'notify_worker_delegation'), \
                     patch.object(team_orchestrator.hook_bridge, 'needs_entry_policy_preflight',
                                  side_effect=needs_preflight, create=True) as needs, \
                     patch.object(team_orchestrator.hook_bridge, 'probe_entry_policy',
                                  side_effect=probe_policy, create=True) as probe:
                    outcome = team_orchestrator._run_dynamic_flow(
                        self.board, sid, cfg, cfg['roles'][0], '看下会话进度', user_goal='看下会话进度',
                        turn_user_text='看下会话进度', worker_executor=executor,
                    )

                self.assertEqual(outcome, 'completed')
                expected_events = (
                    ['lead', 'check'] if scenario == 'settled'
                    else (['lead', 'check', 'probe', 'lead'] if expect_bounce else ['lead', 'check', 'probe'])
                )
                self.assertEqual(events, expected_events)
                replies = [e for e in teams.list_ledger_entries(sid) if e['entry_kind'] == 'role_reply']
                self.assertEqual(len(replies), 1)
                self.assertEqual(
                    replies[0]['text'],
                    '已完成档案绑定并交付最终答复' if expect_bounce else '首次直答草稿',
                )
                self.assertEqual(teams.get_team_session(sid)['state']['hop_count'], 0)
                needs.assert_called_once_with(self.board, 'codex', worker_sid, root_session_id=sid)
                if scenario == 'settled':
                    probe.assert_not_called()
                else:
                    probe.assert_called_once_with(
                        self.board, provider='codex', session_id=worker_sid, root_session_id=sid,
                        role_id='lead', cwd=str(self.workspace), prompt='看下会话进度', archive_mode='coordinator_write',
                        is_coordinator=True, model='aiden_gw/gemini-4-neon',
                    )

    def test_hook_diagnostics_ledger_keeps_failures_and_consecutive_blocks_separate(self):
        role = {'id': 'lead', 'mention': 'lead'}
        shared = {'extension_id': 'archive', 'hook_event_name': 'PreInvocation'}
        error = {'error_kind': 'http_status', 'http_status': 503, 'elapsed_ms': 120,
                 'retryable': True, 'detail': 'HTTP 503'}
        entries = [
            {**shared, **error, 'kind': 'entry_failure'},
            {**shared, **error, 'kind': 'jit_entry_failure'},
            {**shared, 'kind': 'consecutive_block', 'reason': '等待登记', 'consecutive_denials': 2, 'fused': True},
        ]
        board = SimpleNamespace(bump_event_seq=Mock())
        with patch.object(team_orchestrator.hook_bridge, 'get_policy_diagnostics', return_value=entries) as get, \
                patch.object(teams, 'append_ledger_entry') as append:
            team_orchestrator._record_worker_hook_diagnostics(board, 'root', role, 'worker')
        get.assert_called_once_with(board, session_id='worker', root_session_id='root', clear=True)
        board.bump_event_seq.assert_called_once()
        self.assertEqual(len(append.call_args_list), 3)
        messages = [call.args[2] for call in append.call_args_list]
        for message, title in zip(messages, ('入口策略请求失败', '同轮入口补查失败')):
            self.assertIn(title, message)
            for key, value in error.items():
                self.assertIn(f'{key}={value}', message)
        self.assertEqual(messages[-1], '@lead 的 PreInvocation 被扩展 archive 连续拦截（2 次，已熔断）。原因：等待登记')
        self.assertEqual([call.kwargs['meta']['kind'] for call in append.call_args_list],
                         ['entry_failure', 'jit_entry_failure', 'consecutive_block'])

    def test_new_antigravity_worker_uses_role_metadata_and_hook_delegation_response(self):
        for index, receipt in enumerate(({'l4_blocked': True}, {})):
            with self.subTest(receipt=receipt):
                self._check_antigravity_hook_delegation_response(
                    f'70707070-8080-4090-80a0-b0b0b0b0b0a{index}',
                    f'70707070-8080-4090-80a0-b0b0b0b0b0b{index}', receipt,
                )

    def _check_antigravity_hook_delegation_response(self, sid, native_sid, receipt):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        role = next(r for r in cfg['roles'] if r['id'] == '2-2')
        self._register_team_session(sid, cfg)

        def launch(job, *, timeout):
            info = team_orchestrator.antigravity_launches(self.board)[job['launch_id']]
            self.assertTrue(info['team_is_coordinator'])
            self.assertEqual(info['team_archive_mode'], 'coordinator_write')
            self.assertEqual(info['team_mode'], 'dynamic')
            self.assertEqual(info['team_role_spec'], {
                'id': role['id'], 'mention': role['mention'], 'name': role['name'],
                'host': role['host'], 'model': role['model'], 'harness': 'app',
            })
            bound_sid = team_orchestrator._bind_antigravity_app_launch(
                self.board, job['launch_id'], native_sid, authoritative=True,
            )
            self.assertTrue(bound_sid)
            info.update(delegation_notified_sid=bound_sid, delegation_response=receipt)
            return {'ok': True, 'conversation_id': native_sid}

        with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, '', {'direct': True})), \
             patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value=None), \
             patch.object(team_orchestrator, 'run_direct_agentapi_job', side_effect=launch), \
             patch.object(team_orchestrator, 'schedule_hide_background_conversation'), \
             patch.object(team_orchestrator, '_await_worker_reply', return_value='已完成'), \
             patch.object(archive_bridge, 'notify_worker_delegation') as notify:
            result = team_orchestrator._execute_role_step(
                self.board, sid, cfg, role, '开始新会话', dynamic_controller=True, harness_override='app',
            )

        notify.assert_not_called()
        self.assertEqual(result['worker_sid'], session_hosts.canonical('antigravity', native_sid))
        self.assertEqual(result['actual_harness'], 'app')
        self.assertEqual(result['archive_mode'], 'coordinator_write')
        warnings = [e for e in teams.list_ledger_entries(sid) if e['meta'].get('event') == 'l4_archive_blocked']
        self.assertEqual(
            [entry['meta']['worker_session_id'] for entry in warnings],
            [result['worker_sid']] if receipt.get('l4_blocked') else [],
        )

    def test_reused_antigravity_worker_refreshes_role_and_reports_before_dispatch(self):
        sid = '70707070-8080-4090-80a0-b0b0b0b0b0c0'
        worker_sid = '70707070-8080-4090-80a0-b0b0b0b0b0c1'
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        role = next(r for r in cfg['roles'] if r['id'] == '2-2')
        role.update(archive_mode='read_only', session_policy='reuse')
        self._register_team_session(sid, cfg)
        teams.bind_worker_session(sid, role['id'], worker_sid, 'antigravity', worker_sid)
        self.board.sessions[worker_sid] = {'native_session_id': worker_sid, 'endpoint': 'antigravity_app'}
        stale = {
            'team_root_session_id': sid, 'team_role_id': '3-1', 'team_is_coordinator': True,
            'team_archive_mode': 'coordinator_write', 'team_role_spec': {'id': '3-1'},
            'delegation_notified': True, 'delegation_notified_sid': worker_sid,
            'delegation_response': {'l4_blocked': True},
        }
        self.board.antigravity_launches = {
            'first-launch': dict(stale, session_id=worker_sid),
            'second-launch': dict(stale, session_id=worker_sid),
            'other-worker': dict(stale, session_id='other-worker'),
        }

        def dispatch(board, session_id, spec):
            self.assertEqual(session_id, worker_sid)
            notify.assert_called_once_with(
                board, sid, cfg, role, worker_sid, archive_mode='read_only',
                actual_harness='app', cwd=str(self.workspace),
            )
            self.assertEqual(_extract_archive_policy(spec['raw_prompt'])['archive_mode'], 'read_only')
            for key in ('first-launch', 'second-launch'):
                cached = board.antigravity_launches[key]
                self.assertEqual(cached['team_role_id'], role['id'])
                self.assertIs(cached['team_is_coordinator'], False)
                self.assertEqual(cached['team_archive_mode'], 'read_only')
                self.assertEqual(cached['team_role_spec'], {
                    'id': role['id'], 'mention': role['mention'], 'name': role['name'],
                    'host': role['host'], 'model': role['model'], 'harness': 'app',
                })
                self.assertIs(cached['delegation_notified'], True)
                self.assertEqual(cached['delegation_notified_sid'], worker_sid)
                self.assertNotIn('delegation_response', cached)
            self.assertEqual(board.antigravity_launches['other-worker'], dict(stale, session_id='other-worker'))

        with patch.object(team_orchestrator, 'check_native_harness_ready', return_value=(True, '', {})), \
             patch.object(team_orchestrator.antigravity_launch, 'resolve_agy', return_value=None), \
             patch.object(team_orchestrator, '_notify_role_delegation') as notify, \
             patch.object(team_orchestrator, 'dispatch_antigravity_sidecar_followup', side_effect=dispatch) as send, \
             patch.object(team_orchestrator, 'schedule_hide_background_conversation'), \
             patch.object(team_orchestrator, '_await_worker_reply', return_value='已完成'):
            result = team_orchestrator._execute_role_step(
                self.board, sid, cfg, role, '以只读角色续写', harness_override='app',
            )

        send.assert_called_once()
        notify.assert_called_once()
        self.assertEqual(result['worker_sid'], worker_sid)
        self.assertEqual(result['archive_mode'], 'read_only')

    def test_real_launcher_path_notifies_delegation_with_actual_harness_and_root_worker(self):
        """Real orchestrator branch (`worker_executor=None`): upgraded root worker notifies with `coordinator_write` + `app`."""
        server = _MockLarkAIServer()
        try:
            sid = '70707070-8080-4090-80a0-b0b0b0b0b0b0'
            codex_wsid = '70707070-8080-4090-80a0-000000000002'
            cfg = next(p for p in teams.legacy_seed_presets() if p['id'] == 'fast-dev')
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
                self.assertEqual([request['body']['worker_session_id'] for request in server.requests], [sid])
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
                 patch.object(team_orchestrator, '_probe_local_control_plane_ready', return_value=True), \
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

    def test_seed_archive_multi_reader_v1_migration_and_legacy_session_inheritance(self):
        teams.reset_seed_catalog(self.data)
        daily = teams.validate_team_config(teams.daily_dev_preset())
        tiered = teams.validate_team_config(teams.tiered_dev_preset())
        conn = teams._open_db(self.data, write=True)
        try:
            self.assertEqual(
                conn.execute("SELECT value FROM team_meta WHERE key='seed_archive_multi_reader_v1'").fetchone()['value'],
                '1',
            )
            # 1) Unmodified factory `qa` with legacy `skip_context` upgrades idempotently in daily-dev, tiered-dev, and team_roles
            qa_role = teams.validate_role_spec(next(r for r in teams._legacy_seed_roles() if r['id'] == 'qa'))
            with conn:
                for order, preset in enumerate((daily, tiered), start=-1):
                    qa = next(r for r in preset['roles'] if r['id'] == 'qa')
                    qa.update(archive_mode='skip_context', prompt=teams._FACTORY_QA_PROMPT)
                    conn.execute('INSERT OR REPLACE INTO team_presets VALUES(?,?,?,1)',
                                 (preset['id'], json.dumps(preset, ensure_ascii=False), order))
                qa_role['archive_mode'] = 'skip_context'
                conn.execute("UPDATE team_roles SET spec_json=?, updated_at=1 WHERE role_id='qa'",
                             (json.dumps(qa_role, ensure_ascii=False),))
                conn.execute("DELETE FROM team_meta WHERE key='seed_archive_multi_reader_v1'")
        finally:
            conn.close()

        teams.ensure_seeded(self.data)
        conn = teams._open_db(self.data, write=True)
        try:
            first_rows = {
                pid: conn.execute('SELECT spec_json, updated_at FROM team_presets WHERE preset_id=?', (pid,)).fetchone()
                for pid in ('daily-dev', 'tiered-dev')
            }
            first_qa_role = conn.execute("SELECT spec_json, updated_at FROM team_roles WHERE role_id='qa'").fetchone()
        finally:
            conn.close()

        teams.ensure_seeded(self.data)
        conn = teams._open_db(self.data, write=True)
        try:
            for pid in ('daily-dev', 'tiered-dev'):
                second = conn.execute('SELECT spec_json, updated_at FROM team_presets WHERE preset_id=?', (pid,)).fetchone()
                self.assertEqual(second, first_rows[pid])
                qa = next(r for r in json.loads(second['spec_json'])['roles'] if r['id'] == 'qa')
                self.assertEqual(qa['archive_mode'], 'read_only')
            self.assertEqual(json.loads(first_qa_role['spec_json'])['archive_mode'], 'read_only')

            # 2) Customized `qa` (e.g., customized prompt) with explicit `skip_context` is NOT overwritten
            for pid in ('daily-dev', 'tiered-dev'):
                preset = json.loads(first_rows[pid]['spec_json'])
                qa = next(r for r in preset['roles'] if r['id'] == 'qa')
                qa['archive_mode'] = 'skip_context'
                qa['prompt'] += ' 用户自定义真机规则'
                with conn:
                    conn.execute('UPDATE team_presets SET spec_json=?, updated_at=1 WHERE preset_id=?',
                                 (json.dumps(preset, ensure_ascii=False), pid))
            with conn:
                conn.execute("DELETE FROM team_meta WHERE key='seed_archive_multi_reader_v1'")
        finally:
            conn.close()

        teams.ensure_seeded(self.data)
        for pid in ('daily-dev', 'tiered-dev'):
            cat_preset = next(p for p in teams.load_catalog(self.data)['presets'] if p['id'] == pid)
            qa = next(r for r in cat_preset['roles'] if r['id'] == 'qa')
            self.assertEqual(qa['archive_mode'], 'skip_context')

        # 3) Legacy sessions without `_session_overrides` inherit `qa.archive_mode == 'read_only'` cleanly,
        #    while explicit `_session_overrides` or customized `qa` preserves `skip_context`.
        teams.reset_seed_catalog(self.data)
        teams.save_catalog({'presets': [teams.daily_dev_preset(), teams.tiered_dev_preset()]}, self.data)
        for pid, sid, custom_qa in (
            ('daily-dev', 'legacy-qa-daily-factory', False),
            ('tiered-dev', 'legacy-qa-tiered-factory', False),
            ('daily-dev', 'legacy-qa-daily-custom', True),
        ):
            legacy = teams.validate_team_config(
                teams.tiered_dev_preset() if pid == 'tiered-dev' else teams.daily_dev_preset()
            )
            qa = next(r for r in legacy['roles'] if r['id'] == 'qa')
            qa.update(archive_mode='skip_context', prompt=teams._FACTORY_QA_PROMPT)
            if custom_qa:
                qa['prompt'] += ' 会话定制QA'
            teams.enable_team_session(sid, legacy, data_dir=self.data)
            conn = teams._open_db(self.data, write=True)
            try:
                with conn:
                    conn.execute('UPDATE team_sessions SET config_json=? WHERE root_session_id=?',
                                 (json.dumps(legacy, ensure_ascii=False), sid))
            finally:
                conn.close()
            resolved_qa = next(
                r for r in teams.get_team_session(sid, data_dir=self.data)['config']['roles'] if r['id'] == 'qa'
            )
            self.assertEqual(resolved_qa['archive_mode'], 'skip_context' if custom_qa else 'read_only')

        # Explicit user override on a new session stays skip_context
        explicit_cfg = teams.validate_team_config(teams.daily_dev_preset())
        next(r for r in explicit_cfg['roles'] if r['id'] == 'qa')['archive_mode'] = 'skip_context'
        teams.enable_team_session('explicit-skip-session', teams.daily_dev_preset(), data_dir=self.data)
        teams.update_team_session_config('explicit-skip-session', explicit_cfg, data_dir=self.data)
        resolved_explicit_qa = next(
            r for r in teams.get_team_session('explicit-skip-session', data_dir=self.data)['config']['roles']
            if r['id'] == 'qa'
        )
        self.assertEqual(resolved_explicit_qa['archive_mode'], 'skip_context')

    def test_codex_cli_aiden_coordinator_keeps_interactive_archive_binding(self):
        """Codex app-server coordinators (including Aiden Gemini routed @2-2) remain interactive for archive binding."""
        sid = '00fdbee9-bd4c-41e3-b096-9ca543b3b1ef'
        cfg = teams.tiered_dev_preset()
        teams.enable_team_session(sid, cfg, data_dir=self.data)
        by_id = {r['id']: dict(r) for r in cfg['roles']}

        # Coordinator @2-2 routed to Codex app-server (aiden_gw/gemini-4-neon, harness='cli')
        routed_coord = {
            **by_id['2-2'],
            'host': 'codex',
            'harness': 'cli',
            'model': 'aiden_gw/gemini-4-neon',
            'aiden_gemini_origin_host': 'antigravity',
        }
        prompt, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, routed_coord, '为啥前端一直加载不出来任务报告',
            harness='cli', is_coordinator=True, data_dir=self.data,
        )
        policy = _extract_archive_policy(prompt)
        self.assertEqual(policy['archive_mode'], 'coordinator_write')
        self.assertEqual(policy['host'], 'codex')
        self.assertEqual(policy['harness'], 'app')
        self.assertIn('按档案插件明确要求一次性确认绑定', prompt)
        self.assertNotIn('非交互 CLI 通道', prompt)
        self.assertNotIn('严禁弹窗或调用 request_user_input_async', prompt)

        # Subordinate Codex CLI worker (read_only) still reports harness='cli'
        sub_prompt, _ = teams.build_worker_prompt_with_delta(
            sid, cfg, by_id['1-2'], '只读排查接口',
            harness='cli', is_coordinator=False, data_dir=self.data,
        )
        sub_policy = _extract_archive_policy(sub_prompt)
        self.assertEqual(sub_policy['archive_mode'], 'read_only')
        self.assertEqual(sub_policy['harness'], 'cli')

        # Non-interactive Antigravity/Claude CLI coordinators still report harness='cli'
        for host in ('antigravity', 'claude'):
            non_interactive = {**by_id['2-2'], 'host': host, 'harness': 'cli'}
            ni_prompt, _ = teams.build_worker_prompt_with_delta(
                sid, cfg, non_interactive, '排查问题',
                harness='cli', is_coordinator=True, data_dir=self.data,
            )
            self.assertEqual(_extract_archive_policy(ni_prompt)['harness'], 'cli')
            self.assertIn('非交互 CLI 通道', ni_prompt)

        # Delegation notification also reports harness='app' for Codex CLI coordinator_write
        captured = {}
        with patch.object(
            team_orchestrator.archive_bridge,
            'notify_worker_delegation',
            side_effect=lambda *args, **kwargs: captured.update(kwargs) or {'ok': True},
        ):
            team_orchestrator._notify_role_delegation(
                self.board, sid, cfg, routed_coord, '01a25f21-dff3-7351-8a7c-8e6c761636ab',
                archive_mode='coordinator_write', actual_harness='cli', cwd=str(self.workspace),
            )
        self.assertEqual(captured.get('harness'), 'app')

    def test_codex_sync_question_answer_notifies_prompt_entry_hook_before_resuming_tool(self):
        """Blocking request_user_input answers forward <send_user_message_question_reply> before waking Codex."""
        import app_server_bridge
        from tatai.core import hook_bridge

        sid = '01a25f21-dff3-7351-8a7c-8e6c761636ab'
        self.board.sessions[sid] = {
            'session_id': sid, 'native_session_id': sid, 'provider': 'codex', 'cwd': str(self.workspace),
        }
        bridge = app_server_bridge.AppServerBridge.__new__(app_server_bridge.AppServerBridge)
        bridge._question_lock = threading.Lock()
        bridge._expired_question_ids = set()
        bridge.question_reply = app_server_bridge.queue.Queue(maxsize=1)
        bridge._pending_question = {
            'id': 'q-group-1',
            'kind': 'blocking',
            'turn_id': 'turn-1',
            'questions': [{'id': 'q1', 'question': '这次会话要绑定哪份问题档案？'}],
        }
        events = []

        def fake_request_policy(board, event):
            # Must run BEFORE question_reply queue is populated so PreToolUse is unblocked first.
            self.assertTrue(bridge.question_reply.empty())
            events.append(event)
            return {'context': '已绑定问题档案'}

        with patch.object(hook_bridge, 'request_policy', side_effect=fake_request_policy):
            res = hook_bridge.answer_codex_bridge_question(
                self.board, sid, bridge,
                {'question_id': 'q-group-1', 'answers': {'q1': '绑定 4 · GrowthGT逆向系统建设'}},
            )
        self.assertTrue(res['ok'])
        self.assertEqual(bridge.question_reply.get_nowait(), {'q1': ['绑定 4 · GrowthGT逆向系统建设']})
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['hook_event_name'], 'UserPromptSubmit')
        self.assertEqual(events[0]['provider'], 'codex')
        self.assertEqual(events[0]['session_id'], sid)
        self.assertIn('<send_user_message_question_reply>', events[0]['prompt'])
        self.assertIn('绑定 4 · GrowthGT逆向系统建设', events[0]['prompt'])

        # Async questions use turn/steer (which triggers native UserPromptSubmit) and must not double-notify.
        with patch.object(hook_bridge, 'request_policy') as mock_req:
            hook_bridge.notify_codex_sync_question_answer(
                self.board, sid, {'id': 'q-async', 'kind': 'async', 'questions': [{'id': 'q1', 'question': 'Q'}]},
                {'q1': ['A']},
            )
        mock_req.assert_not_called()


if __name__ == '__main__':
    unittest.main()
