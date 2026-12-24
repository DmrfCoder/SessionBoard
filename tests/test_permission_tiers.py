"""Tests for M2-2: seven-endpoint permission tier config, approval ticket HTTP API,
Claude stdio control protocol, Codex approval policy & degradation, and Antigravity ACP integration."""
import base64
import http.client
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_launch
import antigravity_statusline
import app_server_bridge
import claude_launch
import claude_statusline
import cli_continuations
import cli_turn_runner
import confirmation_gate
import session_hosts

from tatai import paths
from tatai.core import board as core_board
from tatai.core.approvals import model as amodel, policy as apolicy, store as astore
from tatai.core.followup_state import _is_cli_runner
from tatai.core.permissions import PermissionSettings, effective_tier
from tatai.hosts.antigravity import acp as agy_acp, app as antigravity_app, state as antigravity_state
from tatai.hosts.codex import turns as codex_turns
from tatai.web import handler as web_handler

DEVICE_ID = base64.urlsafe_b64encode(b'\x11' * 32).rstrip(b'=').decode('ascii')


def _make_exec(path, body):
    path = Path(path)
    path.write_text(body, encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return predicate()


class _BoardTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()

        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

    def req(self, method, path, body=None, *, principal='local'):
        headers = {'Host': f'127.0.0.1:{self.port}'}
        if principal == 'local':
            headers['User-Agent'] = 'Mozilla/5.0 TestBrowser'
            if method in {'POST', 'PUT'}:
                headers['Origin'] = self.origin
        elif principal == 'browser':
            headers['Cookie'] = self.board.auth.session_cookie_header().split(';')[0]
            if method in {'POST', 'PUT'}:
                headers['Origin'] = self.origin
        elif principal == 'guest':
            record = self.board.share_store().create('53eac0f8-7e7a-4d3f-9c5d-7a4feeea35a3')
            headers['X-Tatai-Principal'] = 'share-guest'
            headers['X-Tatai-Share-Id'] = record.share_id_str
            headers['X-Tatai-Connector-Token'] = self.board.connector_token
        elif principal == 'remote_device':
            headers['X-Tatai-Principal'] = 'remote-device'
            headers['X-Tatai-Device-Id'] = DEVICE_ID
            headers['X-Tatai-Connector-Token'] = self.board.connector_token
        elif principal == 'remote_legacy':
            if method in {'POST', 'PUT'}:
                headers['Origin'] = self.origin
        elif principal == 'plugin':
            headers['X-Board-Token'] = self.board.token
        raw = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            parsed = json.loads(data) if data.startswith((b'{', b'[')) else data.decode('utf-8', errors='replace')
            return resp.status, parsed
        finally:
            conn.close()

    def register_session(self, sid, *, provider, native_id=None, origin='cli', endpoint=None, cwd=None, status='completed'):
        native = native_id or sid
        if provider in ('claude', 'antigravity', 'trae'):
            sid = session_hosts.register(provider, native, cwd or str(self.workspace))
        now = time.time()
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid,
                'provider': provider,
                'native_session_id': native,
                'title': f'{provider} test session',
                'cwd': cwd or str(self.workspace),
                'project_name': Path(cwd or self.workspace).name,
                'created_at': now,
                'updated_at': now,
                'last_activity_at': now,
                'status': status,
                'observed_by_board': True,
                'origin': origin,
                **({'endpoint': endpoint} if endpoint else {}),
            }
        return sid


class PermissionSettingsAndHttpTests(_BoardTestBase):
    def test_defaults_validation_persistence_and_remote_access_control(self):
        # 1. Missing permissions.json -> configured=False, runtime fallback turbo/host, recommended ask/host (never turbo)
        st, initial = self.req('GET', '/api/permissions')
        self.assertEqual(st, 200)
        self.assertFalse(initial['configured'])
        self.assertIsNone(initial['remote_cap'])
        for ep in ('claude_app', 'claude_cli', 'codex_app', 'codex_cli', 'antigravity_cli'):
            self.assertEqual(initial['tiers'][ep], apolicy.TURBO)
            self.assertEqual(initial['recommended_tiers'][ep], apolicy.ASK)
            self.assertEqual(initial['endpoints'][ep]['allowed_tiers'], ['ask', 'auto_edit', 'turbo'])
            self.assertFalse(initial['endpoints'][ep]['readonly'])
        for ep in ('antigravity_app', 'trae'):
            self.assertEqual(initial['tiers'][ep], apolicy.HOST)
            self.assertEqual(initial['recommended_tiers'][ep], apolicy.HOST)
            self.assertEqual(initial['endpoints'][ep]['allowed_tiers'], ['host'])
            self.assertTrue(initial['endpoints'][ep]['readonly'])

        # 2. Remote cannot PUT /api/permissions by default -> 403
        st_rem, err_rem = self.req('PUT', '/api/permissions', {'tiers': {'claude_cli': 'ask'}}, principal='remote_device')
        self.assertEqual(st_rem, 403)
        self.assertEqual(err_rem['error'], 'forbidden')

        # 3. Validation rejects invalid tiers/endpoints/caps/ttls with 400
        for bad_payload in (
            {'tiers': {'trae': 'ask'}},
            {'tiers': {'antigravity_app': 'turbo'}},
            {'tiers': {'claude_cli': 'host'}},
            {'tiers': {'unknown_ep': 'ask'}},
            {'remote_cap': 'super_admin'},
            {'ttl_by_endpoint': {'codex_cli': 0}},
            {'ttl_by_endpoint': {'codex_cli': -10}},
            {'ttl_by_endpoint': {'unknown_ep': 60}},
            {'unknown_field': True},
        ):
            st_bad, _ = self.req('PUT', '/api/permissions', bad_payload)
            self.assertEqual(st_bad, 400, bad_payload)

        # 4. Valid local PUT persists 0600 permissions.json, sets configured=True, survives reload
        seq_before = self.board.event_seq
        st_ok, saved = self.req('PUT', '/api/permissions', {
            'tiers': {
                'claude_app': 'ask',
                'claude_cli': 'auto_edit',
                'codex_app': 'ask',
                'codex_cli': 'auto_edit',
                'antigravity_cli': 'ask',
                'antigravity_app': 'host',
                'trae': 'host',
            },
            'remote_cap': 'ask',
            'ttl_by_endpoint': {'claude_cli': 900},
        })
        self.assertEqual(st_ok, 200, saved)
        self.assertTrue(saved['configured'])
        self.assertEqual(saved['tiers']['claude_cli'], 'auto_edit')
        self.assertEqual(saved['remote_cap'], 'ask')
        self.assertEqual(saved['ttl_by_endpoint'], {'claude_cli': 900.0})
        self.assertGreater(self.board.event_seq, seq_before)

        perm_file = self.data / 'permissions.json'
        self.assertTrue(perm_file.is_file())
        self.assertEqual(stat.S_IMODE(perm_file.stat().st_mode), 0o600)

        reloaded = PermissionSettings(perm_file)
        self.assertTrue(reloaded.configured)
        self.assertEqual(reloaded.tier_for_endpoint('claude_cli'), 'auto_edit')
        self.assertEqual(reloaded.remote_cap(), 'ask')
        self.assertEqual(reloaded.ttl_for('claude_cli'), 900.0)
        self.assertEqual(reloaded.ttl_for('codex_cli'), 3600.0)

        # 5. Enabling allow_remote_settings allows remote PUT on tiers (but remote cannot toggle allow_remote_settings)
        st_en, _ = self.req('PUT', '/api/permissions', {'allow_remote_settings': True})
        self.assertEqual(st_en, 200)
        st_r_ok, r_saved = self.req('PUT', '/api/permissions', {'tiers': {'codex_cli': 'ask'}}, principal='remote_device')
        self.assertEqual(st_r_ok, 200)
        self.assertEqual(r_saved['tiers']['codex_cli'], 'ask')
        st_r_toggle, _ = self.req('PUT', '/api/permissions', {'allow_remote_settings': False}, principal='remote_device')
        self.assertEqual(st_r_toggle, 403)

    def test_team_workers_run_turbo_even_when_the_board_asks(self):
        codex_sid = self.register_session('33333333-3333-4333-8333-333333333333', provider='codex', origin='cli', endpoint='codex_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'codex_cli': 'ask'}})
        self.assertEqual(effective_tier(self.board, codex_sid), 'ask')
        from tatai.core import teams
        with patch.object(teams, 'root_for_worker_session', return_value='root-session'):
            self.assertEqual(effective_tier(self.board, codex_sid), 'turbo')

    def test_session_override_remote_cap_and_sessions_listing_fields(self):
        codex_sid = self.register_session('11111111-1111-4111-8111-111111111111', provider='codex', origin='cli', endpoint='codex_cli')
        trae_sid = self.register_session('22222222-2222-4222-8222-222222222222', provider='trae', native_id='a1b2c3d4e5f6a1b2c3d4e5f6', origin='app', endpoint='trae')

        self.req('PUT', '/api/permissions', {'tiers': {'codex_cli': 'turbo'}, 'remote_cap': 'ask'})

        # Local override succeeds and appears in /api/sessions
        st, res = self.req('PUT', f'/api/sessions/{codex_sid}/permission', {'tier': 'ask'})
        self.assertEqual(st, 200, res)
        self.assertEqual(res['permission_tier'], 'ask')
        self.assertEqual(res['permission_override'], 'ask')
        self.assertEqual(effective_tier(self.board, codex_sid), 'ask')

        _, listing = self.req('GET', '/api/sessions')
        by_sid = {row['session_id']: row for row in listing['sessions']}
        self.assertEqual(by_sid[codex_sid]['permission_tier'], 'ask')
        self.assertEqual(by_sid[codex_sid]['permission_override'], 'ask')
        self.assertEqual(by_sid[codex_sid]['pending_approvals'], 0)
        self.assertEqual(by_sid[trae_sid]['permission_tier'], 'host')
        self.assertIsNone(by_sid[trae_sid]['permission_override'])

        # Remote cannot raise session override above remote_cap ('ask') -> 403
        st_hi, _ = self.req('PUT', f'/api/sessions/{codex_sid}/permission', {'tier': 'auto_edit'}, principal='remote_device')
        self.assertEqual(st_hi, 403)
        st_hi2, _ = self.req('PUT', f'/api/sessions/{codex_sid}/permission', {'tier': 'turbo'}, principal='remote_device')
        self.assertEqual(st_hi2, 403)
        # Remote also cannot clear 'ask' override back to endpoint default 'turbo' (exceeds cap) -> 403
        st_clr_rem, _ = self.req('PUT', f'/api/sessions/{codex_sid}/permission', {'tier': None}, principal='remote_device')
        self.assertEqual(st_clr_rem, 403)
        # Remote CAN set 'ask' (<= cap)
        st_rem_ask, _ = self.req('PUT', f'/api/sessions/{codex_sid}/permission', {'tier': 'ask'}, principal='remote_device')
        self.assertEqual(st_rem_ask, 200)

        # Local clears override -> reverts to endpoint tier ('turbo')
        st_clr, clr = self.req('PUT', f'/api/sessions/{codex_sid}/permission', {'tier': None})
        self.assertEqual(st_clr, 200)
        self.assertEqual(clr['permission_tier'], 'turbo')
        self.assertIsNone(clr['permission_override'])

        # Host-only endpoint (trae) rejects non-null override with 400
        st_trae, _ = self.req('PUT', f'/api/sessions/{trae_sid}/permission', {'tier': 'ask'})
        self.assertEqual(st_trae, 400)

        # Unknown session -> 404
        st_404, _ = self.req('PUT', '/api/sessions/99999999-9999-4999-8999-999999999999/permission', {'tier': 'ask'})
        self.assertEqual(st_404, 404)


class ApprovalHttpApiTests(_BoardTestBase):
    def test_approvals_list_detail_decide_status_codes_events_and_summary(self):
        sid = self.register_session('33333333-3333-4333-8333-333333333333', provider='claude', native_id='33333333-3333-4333-8333-333333333333', origin='cli', endpoint='claude_cli')
        # Set claude_cli to auto_edit and remote_cap to ask (so remote is capped to deny* only!)
        self.req('PUT', '/api/permissions', {'tiers': {'claude_cli': 'auto_edit'}, 'remote_cap': 'ask'})

        delivered = []
        seq0 = self.board.event_seq
        t1 = self.board.approvals.open(
            session_id=sid,
            turn_id='turn-1',
            endpoint='claude_cli',
            channel='claude_stdio',
            kind='command',
            tool='Bash',
            title='pytest -q',
            summary='Run tests',
            detail={'command': 'pytest -q', 'cwd': str(self.workspace), 'raw': {'command': 'pytest -q'}},
            options=amodel.DECISIONS,
            on_decide=delivered.append,
        )
        # Opening ticket bumps SSE event_seq
        self.assertGreater(self.board.event_seq, seq0)

        # /api/summary counts pending approval session in needs_action_count
        _, summary1 = self.req('GET', '/api/summary')
        self.assertEqual(summary1['needs_action_count'], 1)

        # /api/sessions reports pending_approvals=1 and needs_approval=True
        _, sess1 = self.req('GET', '/api/sessions')
        row1 = next(r for r in sess1['sessions'] if r['session_id'] == sid)
        self.assertEqual(row1['pending_approvals'], 1)
        self.assertTrue(row1['needs_approval'])

        # GET /api/approvals: local sees all 5 actions, remote sees ONLY deny* (due to remote_cap='ask' < 'auto_edit')
        st_l, list_local = self.req('GET', f'/api/approvals?session_id={sid}&state=pending', principal='local')
        self.assertEqual(st_l, 200)
        self.assertEqual(list_local['count'], 1)
        self.assertEqual(list_local['approvals'][0]['actions'], list(amodel.DECISIONS))

        st_r, list_remote = self.req('GET', f'/api/approvals?session_id={sid}&state=pending', principal='remote_device')
        self.assertEqual(st_r, 200)
        self.assertEqual(list_remote['approvals'][0]['actions'], [amodel.DENY, amodel.DENY_WITH_MESSAGE, amodel.DENY_AND_STOP])

        # GET /api/approvals/<id> returns detail & 404 on unknown
        st_d, detail = self.req('GET', f"/api/approvals/{t1['id']}")
        self.assertEqual(st_d, 200)
        self.assertEqual(detail['detail']['command'], 'pytest -q')
        self.assertEqual(self.req('GET', '/api/approvals/apr_missing_0000')[0], 404)

        # Status code mappings on POST /api/approvals/<id>/decide:
        # 404 not_found
        self.assertEqual(self.req('POST', '/api/approvals/apr_missing_0000/decide', {'decision': 'allow_once'})[0], 404)
        # 400 invalid_decision
        st_inv, body_inv = self.req('POST', f"/api/approvals/{t1['id']}/decide", {'decision': 'bogus'})
        self.assertEqual((st_inv, body_inv['code']), (400, astore.INVALID))
        # 400 message_required
        st_msg, body_msg = self.req('POST', f"/api/approvals/{t1['id']}/decide", {'decision': 'deny_with_message', 'message': '   '})
        self.assertEqual((st_msg, body_msg['code']), (400, astore.MESSAGE_REQUIRED))
        # 403 forbidden (remote capped)
        st_forb, body_forb = self.req('POST', f"/api/approvals/{t1['id']}/decide", {'decision': 'allow_once'}, principal='remote_device')
        self.assertEqual((st_forb, body_forb['code']), (403, astore.FORBIDDEN))

        # 200 decided (local)
        seq1 = self.board.event_seq
        st_ok, body_ok = self.req('POST', f"/api/approvals/{t1['id']}/decide", {'decision': 'allow_once'})
        self.assertEqual((st_ok, body_ok['ok'], body_ok['code'], body_ok['delivered']), (200, True, astore.OK, True))
        self.assertEqual(body_ok['ticket']['decided_by']['via'], 'local')
        self.assertEqual(len(delivered), 1)
        self.assertGreater(self.board.event_seq, seq1)

        # 409 already_decided
        st_dup, body_dup = self.req('POST', f"/api/approvals/{t1['id']}/decide", {'decision': 'deny'})
        self.assertEqual((st_dup, body_dup['code']), (409, astore.ALREADY_DECIDED))

        # needs_action_count returns to 0
        _, summary2 = self.req('GET', '/api/summary')
        self.assertEqual(summary2['needs_action_count'], 0)

        # 400 not_offered (ticket without deny_with_message)
        t2 = self.board.approvals.open(
            session_id=sid, endpoint='claude_cli', channel='codex_app_server', kind='command',
            tool='cmd', title='ls', options=[amodel.ALLOW_ONCE, amodel.DENY, amodel.DENY_AND_STOP],
        )
        st_no, body_no = self.req('POST', f"/api/approvals/{t2['id']}/decide", {'decision': 'deny_with_message', 'message': 'no'})
        self.assertEqual((st_no, body_no['code']), (400, astore.NOT_OFFERED))

        # 200 remote decide with device_id recorded when allowed (deny is allowed even when capped)
        st_rdec, body_rdec = self.req('POST', f"/api/approvals/{t2['id']}/decide", {'decision': 'deny'}, principal='remote_device')
        self.assertEqual(st_rdec, 200)
        self.assertEqual(body_rdec['ticket']['decided_by']['via'], 'remote')
        self.assertEqual(body_rdec['ticket']['decided_by']['device_id'], DEVICE_ID)

        # 409 closed (superseded)
        t3 = self.board.approvals.open(
            session_id=sid, endpoint='claude_cli', channel='claude_stdio', kind='command',
            tool='Bash', title='echo 1', options=amodel.DECISIONS,
        )
        self.board.approvals.supersede(t3['id'])
        st_cl, body_cl = self.req('POST', f"/api/approvals/{t3['id']}/decide", {'decision': 'allow_once'})
        self.assertEqual((st_cl, body_cl['code']), (409, astore.CLOSED))

        # 409 expired
        t4 = self.board.approvals.open(
            session_id=sid, endpoint='claude_cli', channel='claude_stdio', kind='command',
            tool='Bash', title='echo 2', options=amodel.DECISIONS, ttl=0.01,
        )
        time.sleep(0.05)
        st_exp, body_exp = self.req('POST', f"/api/approvals/{t4['id']}/decide", {'decision': 'allow_once'})
        self.assertEqual((st_exp, body_exp['code']), (409, astore.EXPIRED_CODE))


class ClaudeStdioApprovalTests(_BoardTestBase):
    def test_build_claude_command_modes_stdio_and_allowed_rules(self):
        legacy = cli_turn_runner.build_claude_command(
            str(self.workspace), 'hello', claude_bin='/bin/claude',
        )
        self.assertEqual(legacy[legacy.index('--permission-mode') + 1], 'bypassPermissions')
        self.assertNotIn('--input-format', legacy)
        self.assertEqual(legacy[-2:], ['--', 'hello'])

        ask_cmd = cli_turn_runner.build_claude_command(
            str(self.workspace), 'hello', claude_bin='/bin/claude', permission_tier='ask',
            allowed_rules=['Bash(pytest -q)'],
        )
        self.assertEqual(ask_cmd[ask_cmd.index('--permission-mode') + 1], 'default')
        self.assertEqual(ask_cmd[ask_cmd.index('--input-format') + 1], 'stream-json')
        self.assertEqual(ask_cmd[ask_cmd.index('--permission-prompt-tool') + 1], 'stdio')
        self.assertNotIn('--', ask_cmd)
        settings = json.loads(ask_cmd[ask_cmd.index('--settings') + 1])
        self.assertEqual(settings['permissions']['allow'], ['Bash(pytest -q)'])

        ae_cmd = cli_turn_runner.build_claude_command(
            str(self.workspace), 'hello', claude_bin='/bin/claude', permission_tier='auto_edit',
        )
        self.assertEqual(ae_cmd[ae_cmd.index('--permission-mode') + 1], 'acceptEdits')
        self.assertIn('--permission-prompt-tool', ae_cmd)

        turbo_stdio = cli_turn_runner.build_claude_command(
            str(self.workspace), 'hello', claude_bin='/bin/claude', permission_tier='turbo', stdio_control=True,
        )
        self.assertEqual(turbo_stdio[turbo_stdio.index('--permission-mode') + 1], 'bypassPermissions')
        self.assertIn('--permission-prompt-tool', turbo_stdio)

    def test_claude_stdio_approval_session_memory_deny_message_question_and_hook_silence(self):
        native_id = '44444444-4444-4444-8444-444444444444'
        sid = self.register_session(native_id, provider='claude', native_id=native_id, origin='cli', endpoint='claude_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'claude_cli': 'ask'}})

        # PermissionRequest hook on a CLI turn never returns a permission decision
        st_h, hook_res = self.req('POST', '/internal/claude-hooks', {
            'hook_event_name': 'PermissionRequest',
            'session_id': native_id,
            'cwd': str(self.workspace),
            'cliRunner': True,
            'rootSessionId': sid,
            'tool_name': 'Bash',
            'tool_input': {'command': 'echo hi'},
        }, principal='plugin')
        self.assertEqual(st_h, 200)
        self.assertIsNone(hook_res['output'])
        self.assertIsNone(hook_res['wait'])

        # Fake Claude CLI script that speaks stream-json stdio control protocol
        trace_log = self.root / 'claude_stdin.jsonl'
        fake_claude = _make_exec(
            self.root / 'fake_claude.py',
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'log = open({str(trace_log)!r}, "a", encoding="utf-8")\n'
            f'def rd():\n'
            f'    line = sys.stdin.readline()\n'
            f'    if not line: return None\n'
            f'    msg = json.loads(line)\n'
            f'    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()\n'
            f'    return msg\n'
            f'user_msg = rd()\n'
            f'print(json.dumps({{"type": "system", "session_id": {native_id!r}, "model": "claude-sonnet-4-6"}}), flush=True)\n'
            f'# 1. AskUserQuestion via can_use_tool\n'
            f'print(json.dumps({{"type": "control_request", "request_id": "req-askq", "request": {{\n'
            f'    "subtype": "can_use_tool", "tool_name": "AskUserQuestion", "tool_use_id": "tu_q",\n'
            f'    "input": {{"questions": [{{"question": "选择框架？", "options": [{{"label": "React"}}, {{"label": "Vue"}}]}}]}}\n'
            f'}}}}), flush=True)\n'
            f'q_resp = rd()\n'
            f'# 2. Bash command with localSettings permission suggestion -> user chooses allow_session\n'
            f'print(json.dumps({{"type": "control_request", "request_id": "req-bash1", "request": {{\n'
            f'    "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "tu_b1",\n'
            f'    "input": {{"command": "python3 -c \\"print(42)\\"", "description": "Print 42"}},\n'
            f'    "description": "Print 42",\n'
            f'    "decision_reason": "Run command",\n'
            f'    "permission_suggestions": [{{"type": "addRules", "behavior": "allow", "destination": "localSettings",\n'
            f'        "rules": [{{"toolName": "Bash", "ruleContent": "python3 -c \\"print(42)\\""}}]}}]\n'
            f'}}}}), flush=True)\n'
            f'b1_resp = rd()\n'
            f'# 3. Write file -> user chooses deny_with_message\n'
            f'print(json.dumps({{"type": "control_request", "request_id": "req-write1", "request": {{\n'
            f'    "subtype": "can_use_tool", "tool_name": "Write", "tool_use_id": "tu_w1",\n'
            f'    "input": {{"file_path": {str(self.workspace / "out.txt")!r}, "content": "hello"}}\n'
            f'}}}}), flush=True)\n'
            f'w1_resp = rd()\n'
            f'# 4. Cancelled request -> control_cancel_request supersedes it\n'
            f'print(json.dumps({{"type": "control_request", "request_id": "req-cancel", "request": {{\n'
            f'    "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "tu_c1",\n'
            f'    "input": {{"command": "sleep 1"}}\n'
            f'}}}}), flush=True)\n'
            f'print(json.dumps({{"type": "control_cancel_request", "request_id": "req-cancel"}}), flush=True)\n'
            f'print(json.dumps({{"type": "result", "result": "完成一轮"}}), flush=True)\n'
            f'# Wait for stdin EOF (proves runner closes stdin on result)\n'
            f'sys.stdin.read()\n',
        )

        with patch.object(claude_launch, 'resolve_claude', return_value=str(fake_claude)):
            st_f, _ = self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '执行测试',
                'client_request_id': 'req-claude-stdio-1',
            })
            self.assertEqual(st_f, 202)

            # 1. Wait for AskUserQuestion card on /questions (NOT /approvals!)
            q_groups = _wait_until(lambda: self.req('GET', f'/api/sessions/{sid}/questions')[1]['pending'])
            self.assertEqual(len(q_groups), 1)
            self.assertEqual(self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['count'], 0)
            st_ans, _ = self.req('POST', f'/api/sessions/{sid}/questions', {
                'question_id': q_groups[0]['id'],
                'turn_id': q_groups[0]['turn_id'],
                'answers': {'q0': 'React'},
            })
            self.assertEqual(st_ans, 200)

            # 2. Wait for Bash approval ticket -> decide allow_session
            bash_ticket = _wait_until(lambda: (self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] or [None])[0])
            self.assertEqual(bash_ticket['tool'], 'Bash')
            self.assertEqual(bash_ticket['channel'], 'claude_stdio')
            st_dec1, dec1 = self.req('POST', f"/api/approvals/{bash_ticket['id']}/decide", {'decision': 'allow_session'})
            self.assertEqual((st_dec1, dec1['delivered']), (200, True))

            # 3. Wait for Write approval ticket -> decide deny_with_message
            write_ticket = _wait_until(lambda: next(
                (t for t in self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] if t['tool'] == 'Write'),
                None,
            ))
            self.assertEqual(write_ticket['detail']['files'][0]['path'], str(self.workspace / 'out.txt'))
            st_dec2, dec2 = self.req('POST', f"/api/approvals/{write_ticket['id']}/decide", {
                'decision': 'deny_with_message',
                'message': '不要写入 out.txt，改为打印即可',
            })
            self.assertEqual((st_dec2, dec2['delivered']), (200, True))

            # 4. Wait for turn completion
            done = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('status') == 'completed')
            self.assertTrue(done)

        # Verify stdin messages sent to fake Claude
        sent = [json.loads(line) for line in trace_log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(sent[0]['type'], 'user')
        by_rid = {
            m['response']['request_id']: m['response']['response']
            for m in sent if m.get('type') == 'control_response'
        }
        # AskUserQuestion answer returned in updatedInput.answers
        self.assertEqual(by_rid['req-askq']['behavior'], 'allow')
        self.assertEqual(by_rid['req-askq']['updatedInput']['answers'], {'选择框架？': 'React'})
        # allow_session forced destination to 'session' (NEVER 'localSettings'!)
        self.assertEqual(by_rid['req-bash1']['behavior'], 'allow')
        self.assertEqual(by_rid['req-bash1']['updatedPermissions'][0]['destination'], 'session')
        # deny_with_message forwarded custom message
        self.assertEqual(by_rid['req-write1']['behavior'], 'deny')
        self.assertEqual(by_rid['req-write1']['message'], '不要写入 out.txt，改为打印即可')

        # Verify cancelled ticket became superseded
        all_tickets = self.board.approvals.list(session_id=sid)
        superseded = [t for t in all_tickets if t['state'] == amodel.SUPERSEDED]
        self.assertTrue(any('sleep 1' in t['title'] for t in superseded))

        # 5. Cross-turn session rule: next turn auto-resolves identical Bash AND includes it in --settings
        trace_log2 = self.root / 'claude_stdin_2.jsonl'
        args_log = self.root / 'claude_args_2.json'
        fake_claude2 = _make_exec(
            self.root / 'fake_claude2.py',
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'open({str(args_log)!r}, "w").write(json.dumps(sys.argv[1:]))\n'
            f'log = open({str(trace_log2)!r}, "w", encoding="utf-8")\n'
            f'log.write(sys.stdin.readline()); log.flush()\n'
            f'print(json.dumps({{"type": "control_request", "request_id": "req-bash2", "request": {{\n'
            f'    "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "tu_b2",\n'
            f'    "input": {{"command": "python3 -c \\"print(42)\\""}}\n'
            f'}}}}), flush=True)\n'
            f'log.write(sys.stdin.readline()); log.flush()\n'
            f'print(json.dumps({{"type": "result", "result": "自动放行"}}), flush=True)\n'
            f'sys.stdin.read()\n',
        )
        with patch.object(claude_launch, 'resolve_claude', return_value=str(fake_claude2)):
            before_count = len(self.board.approvals.list(session_id=sid))
            st_f2, _ = self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '再跑一次',
                'client_request_id': 'req-claude-stdio-2',
            })
            self.assertEqual(st_f2, 202)
            done2 = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('status') == 'completed')
            self.assertTrue(done2)
            # No new approval ticket opened!
            self.assertEqual(len(self.board.approvals.list(session_id=sid)), before_count)

        argv2 = json.loads(args_log.read_text(encoding='utf-8'))
        settings2 = json.loads(argv2[argv2.index('--settings') + 1])
        self.assertIn('Bash(python3 -c "print(42)")', settings2['permissions']['allow'])
        sent2 = [json.loads(line) for line in trace_log2.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(sent2[1]['response']['response']['behavior'], 'allow')

    def test_claude_stdio_interrupt_sends_control_request_and_supersedes_tickets(self):
        native_id = '55555555-5555-4555-8555-555555555555'
        sid = self.register_session(native_id, provider='claude', native_id=native_id, origin='cli', endpoint='claude_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'claude_cli': 'ask'}})

        trace_log = self.root / 'claude_int.jsonl'
        fake_claude = _make_exec(
            self.root / 'fake_claude_int.py',
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'log = open({str(trace_log)!r}, "w", encoding="utf-8")\n'
            f'log.write(sys.stdin.readline()); log.flush()\n'
            f'print(json.dumps({{"type": "control_request", "request_id": "req-hold", "request": {{\n'
            f'    "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "tu_h",\n'
            f'    "input": {{"command": "rm -rf /tmp/never"}}\n'
            f'}}}}), flush=True)\n'
            f'line = sys.stdin.readline()\n'
            f'log.write(line); log.flush()\n'
            f'print(json.dumps({{"type": "control_cancel_request", "request_id": "req-hold"}}), flush=True)\n'
            f'print(json.dumps({{"type": "result", "subtype": "error_during_execution", "result": "interrupted"}}), flush=True)\n',
        )
        with patch.object(claude_launch, 'resolve_claude', return_value=str(fake_claude)):
            st_f, _ = self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '挂起测试',
                'client_request_id': 'req-claude-int-1',
            })
            self.assertEqual(st_f, 202)
            ticket = _wait_until(lambda: (self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] or [None])[0])
            self.assertIsNotNone(ticket)

            # Decide deny_and_stop -> sends interrupt control_request and ends turn stopped=True
            st_d, _ = self.req('POST', f"/api/approvals/{ticket['id']}/decide", {'decision': 'deny_and_stop'})
            self.assertEqual(st_d, 200)
            stopped = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('stopped'))
            self.assertTrue(stopped)

        sent = [json.loads(line) for line in trace_log.read_text(encoding='utf-8').splitlines()]
        self.assertTrue(any(m.get('type') == 'control_request' and (m.get('request') or {}).get('subtype') == 'interrupt' for m in sent))

    def test_claude_stdio_http_interrupt_supersedes_pending_ticket(self):
        native_id = '56565656-5656-4565-8565-565656565656'
        sid = self.register_session(native_id, provider='claude', native_id=native_id, origin='cli', endpoint='claude_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'claude_cli': 'ask'}})

        trace_log = self.root / 'claude_http_int.jsonl'
        fake_claude = _make_exec(
            self.root / 'fake_claude_http_int.py',
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'log = open({str(trace_log)!r}, "w", encoding="utf-8")\n'
            f'log.write(sys.stdin.readline()); log.flush()\n'
            f'print(json.dumps({{"type": "control_request", "request_id": "req-hold2", "request": {{\n'
            f'    "subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": "tu_h2",\n'
            f'    "input": {{"command": "echo hold"}}\n'
            f'}}}}), flush=True)\n'
            f'line = sys.stdin.readline()\n'
            f'log.write(line); log.flush()\n'
            f'print(json.dumps({{"type": "result", "subtype": "error_during_execution", "result": "interrupted"}}), flush=True)\n',
        )
        with patch.object(claude_launch, 'resolve_claude', return_value=str(fake_claude)):
            self.assertEqual(self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '中断测试',
                'client_request_id': 'req-claude-int-2',
            })[0], 202)
            ticket = _wait_until(lambda: (self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] or [None])[0])
            self.assertIsNotNone(ticket)
            st_i, _ = self.req('POST', f'/api/sessions/{sid}/interrupt', {})
            self.assertEqual(st_i, 202)
            stopped = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('stopped'))
            self.assertTrue(stopped)

        settled = self.board.approvals.get(ticket['id'])
        self.assertEqual(settled['state'], amodel.SUPERSEDED)
        sent = [json.loads(line) for line in trace_log.read_text(encoding='utf-8').splitlines()]
        self.assertTrue(any(m.get('type') == 'control_request' and (m.get('request') or {}).get('subtype') == 'interrupt' for m in sent))


class CodexApprovalPolicyTests(_BoardTestBase):
    def test_codex_ask_filechange_diff_merge_session_rule_legacy_and_cancel_fallback(self):
        sid = self.register_session('66666666-6666-4666-8666-666666666666', provider='codex', origin='cli', endpoint='codex_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'codex_cli': 'ask'}})

        rpc_log = self.root / 'codex_ask.jsonl'
        target_file = str(self.workspace / 'hello.py')
        fake_codex = _make_exec(
            self.root / 'fake_codex_ask.py',
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'log = open({str(rpc_log)!r}, "w", encoding="utf-8")\n'
            f'def rd():\n'
            f'    line = sys.stdin.readline()\n'
            f'    if not line: return None\n'
            f'    msg = json.loads(line)\n'
            f'    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()\n'
            f'    return msg\n'
            f'while True:\n'
            f'    msg = rd()\n'
            f'    if msg is None: break\n'
            f'    m, rid = msg.get("method"), msg.get("id")\n'
            f'    if m == "initialize":\n'
            f'        print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)\n'
            f'    elif m == "thread/resume":\n'
            f'        print(json.dumps({{"id": rid, "result": {{"thread": {{"id": {sid!r}}}}}}}), flush=True)\n'
            f'    elif m == "turn/start":\n'
            f'        print(json.dumps({{"id": rid, "result": {{"turn": {{"id": "t-ask-1"}}}}}}), flush=True)\n'
            f'        # 1. item/started carries fileChange diff; requestApproval carries only itemId\n'
            f'        print(json.dumps({{"method": "item/started", "params": {{"item": {{\n'
            f'            "id": "fc-1", "type": "fileChange",\n'
            f'            "changes": [{{"path": {target_file!r}, "kind": {{"type": "add"}}, "diff": "+print(1)\\n"}}]\n'
            f'        }}}}}}), flush=True)\n'
            f'        print(json.dumps({{"id": 101, "method": "item/fileChange/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ask-1", "itemId": "fc-1"}}}}), flush=True)\n'
            f'        rd()\n'
            f'        # 2. commandExecution with acceptForSession offered -> user chooses allow_session\n'
            f'        print(json.dumps({{"id": 102, "method": "item/commandExecution/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ask-1", "itemId": "cmd-1",\n'
            f'                "command": "pytest -q", "cwd": {str(self.workspace)!r},\n'
            f'                "availableDecisions": ["accept", "acceptForSession", "decline", "cancel"]}}}}), flush=True)\n'
            f'        rd()\n'
            f'        # 3. Same command again -> board SessionRules auto-resolves with accept (no ticket)\n'
            f'        print(json.dumps({{"id": 103, "method": "item/commandExecution/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ask-1", "itemId": "cmd-2",\n'
            f'                "command": "pytest -q", "cwd": {str(self.workspace)!r},\n'
            f'                "availableDecisions": ["accept", "cancel"]}}}}), flush=True)\n'
            f'        rd()\n'
            f'        # 4. Command without decline in availableDecisions -> deny maps to cancel\n'
            f'        print(json.dumps({{"id": 104, "method": "item/commandExecution/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ask-1", "itemId": "cmd-3",\n'
            f'                "command": "rm foo", "cwd": {str(self.workspace)!r},\n'
            f'                "availableDecisions": ["accept", {{"acceptWithExecpolicyAmendment": {{}}}}, "cancel"]}}}}), flush=True)\n'
            f'        rd()\n'
            f'        # 5. Legacy execCommandApproval -> allow_once replies approved\n'
            f'        print(json.dumps({{"id": 105, "method": "execCommandApproval",\n'
            f'            "params": {{"command": ["echo", "hi"], "cwd": {str(self.workspace)!r}}}}}), flush=True)\n'
            f'        rd()\n'
            f'        # 6. Host withdraws request via serverRequest/resolved\n'
            f'        print(json.dumps({{"id": 106, "method": "item/commandExecution/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ask-1", "itemId": "cmd-w",\n'
            f'                "command": "whoami", "cwd": {str(self.workspace)!r}}}}}), flush=True)\n'
            f'        print(json.dumps({{"method": "serverRequest/resolved", "params": {{"requestId": 106}}}}), flush=True)\n'
            f'        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": {sid!r}, "turn": {{"id": "t-ask-1", "status": "completed"}}}}}}), flush=True)\n'
            f'        break\n',
        )

        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            st_f, _ = self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '修改并测试',
                'client_request_id': 'req-codex-ask-1',
            })
            self.assertEqual(st_f, 202)

            # 1. File change ticket has merged diff from item/started
            t_fc = _wait_until(lambda: next(
                (t for t in self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] if t['kind'] == 'file_change'),
                None,
            ))
            self.assertEqual(t_fc['detail']['files'][0]['path'], target_file)
            self.assertEqual(t_fc['detail']['files'][0]['change'], 'add')
            self.assertIn('+print(1)', t_fc['detail']['files'][0]['diff'])
            self.assertNotIn(amodel.DENY_WITH_MESSAGE, t_fc['options'])
            self.assertEqual(self.req('POST', f"/api/approvals/{t_fc['id']}/decide", {'decision': 'allow_once'})[0], 200)

            # 2. First pytest -> allow_session
            t_c1 = _wait_until(lambda: next(
                (t for t in self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] if 'pytest' in t['title']),
                None,
            ))
            self.assertEqual(self.req('POST', f"/api/approvals/{t_c1['id']}/decide", {'decision': 'allow_session'})[0], 200)

            # 3. Second pytest auto-resolves; next pending ticket is 'rm foo' -> deny
            t_c3 = _wait_until(lambda: next(
                (t for t in self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] if 'rm foo' in t['title']),
                None,
            ))
            self.assertEqual(self.req('POST', f"/api/approvals/{t_c3['id']}/decide", {'decision': 'deny'})[0], 200)

            # 4. Legacy execCommandApproval -> allow_once
            t_leg = _wait_until(lambda: next(
                (t for t in self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] if 'echo hi' in t['title']),
                None,
            ))
            self.assertEqual(self.req('POST', f"/api/approvals/{t_leg['id']}/decide", {'decision': 'allow_once'})[0], 200)

            done = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('status') == 'completed')
            self.assertTrue(done)

        sent = [json.loads(line) for line in rpc_log.read_text(encoding='utf-8').splitlines()]
        by_method = {m['method']: m['params'] for m in sent if 'method' in m and 'params' in m}
        self.assertEqual(by_method['thread/resume']['approvalPolicy'], 'untrusted')
        self.assertEqual(by_method['thread/resume']['sandbox'], 'workspace-write')
        self.assertEqual(by_method['turn/start']['approvalPolicy'], 'untrusted')
        self.assertEqual(by_method['turn/start']['sandboxPolicy']['type'], 'workspaceWrite')

        replies = {m['id']: m['result'] for m in sent if 'result' in m}
        self.assertEqual(replies[101], {'decision': 'accept'})
        self.assertEqual(replies[102], {'decision': 'acceptForSession'})
        self.assertEqual(replies[103], {'decision': 'accept'})
        self.assertEqual(replies[104], {'decision': 'cancel'})
        self.assertEqual(replies[105], {'decision': 'approved'})

        # Withdrawn request 106 was superseded
        all_t = self.board.approvals.list(session_id=sid)
        self.assertTrue(any('whoami' in t['title'] and t['state'] == amodel.SUPERSEDED for t in all_t))

    def test_codex_auto_edit_auto_approves_workspace_patch_and_prompts_for_command_and_outside_patch(self):
        sid = self.register_session('77777777-7777-4777-8777-777777777777', provider='codex', origin='cli', endpoint='codex_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'codex_cli': 'auto_edit'}})

        inside_file = str(self.workspace / 'inside.py')
        outside_file = str(self.root / 'outside.py')
        rpc_log = self.root / 'codex_ae.jsonl'
        fake_codex = _make_exec(
            self.root / 'fake_codex_ae.py',
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'log = open({str(rpc_log)!r}, "w", encoding="utf-8")\n'
            f'def rd():\n'
            f'    line = sys.stdin.readline()\n'
            f'    if not line: return None\n'
            f'    msg = json.loads(line)\n'
            f'    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()\n'
            f'    return msg\n'
            f'while True:\n'
            f'    msg = rd()\n'
            f'    if msg is None: break\n'
            f'    m, rid = msg.get("method"), msg.get("id")\n'
            f'    if m == "initialize":\n'
            f'        print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)\n'
            f'    elif m == "thread/resume":\n'
            f'        print(json.dumps({{"id": rid, "result": {{"thread": {{"id": {sid!r}}}}}}}), flush=True)\n'
            f'    elif m == "turn/start":\n'
            f'        print(json.dumps({{"id": rid, "result": {{"turn": {{"id": "t-ae-1"}}}}}}), flush=True)\n'
            f'        # 1. Workspace fileChange -> auto-approved with accept (0 tickets!)\n'
            f'        print(json.dumps({{"method": "item/started", "params": {{"item": {{\n'
            f'            "id": "fc-in", "type": "fileChange",\n'
            f'            "changes": [{{"path": {inside_file!r}, "kind": {{"type": "update"}}, "diff": "+ok\\n"}}]\n'
            f'        }}}}}}), flush=True)\n'
            f'        print(json.dumps({{"id": 201, "method": "item/fileChange/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ae-1", "itemId": "fc-in"}}}}), flush=True)\n'
            f'        rd()\n'
            f'        # 2. Outside-workspace fileChange -> MUST open ticket!\n'
            f'        print(json.dumps({{"method": "item/started", "params": {{"item": {{\n'
            f'            "id": "fc-out", "type": "fileChange",\n'
            f'            "changes": [{{"path": {outside_file!r}, "kind": {{"type": "add"}}, "diff": "+ext\\n"}}]\n'
            f'        }}}}}}), flush=True)\n'
            f'        print(json.dumps({{"id": 202, "method": "item/fileChange/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ae-1", "itemId": "fc-out"}}}}), flush=True)\n'
            f'        rd()\n'
            f'        # 3. Command in auto_edit -> MUST open ticket!\n'
            f'        print(json.dumps({{"id": 203, "method": "item/commandExecution/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ae-1", "itemId": "cmd-ae",\n'
            f'                "command": "npm test", "cwd": {str(self.workspace)!r}}}}}), flush=True)\n'
            f'        rd()\n'
            f'        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": {sid!r}, "turn": {{"id": "t-ae-1", "status": "completed"}}}}}}), flush=True)\n'
            f'        break\n',
        )

        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            st_f, _ = self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '自动编辑测试',
                'client_request_id': 'req-codex-ae-1',
            })
            self.assertEqual(st_f, 202)

            # First ticket MUST be outside.py (inside.py was auto-approved!)
            t_out = _wait_until(lambda: (self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] or [None])[0])
            self.assertEqual(t_out['detail']['files'][0]['path'], outside_file)
            self.assertEqual(self.req('POST', f"/api/approvals/{t_out['id']}/decide", {'decision': 'allow_once'})[0], 200)

            # Second ticket is command 'npm test'
            t_cmd = _wait_until(lambda: next(
                (t for t in self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] if 'npm test' in t['title']),
                None,
            ))
            self.assertEqual(self.req('POST', f"/api/approvals/{t_cmd['id']}/decide", {'decision': 'allow_once'})[0], 200)

            done = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('status') == 'completed')
            self.assertTrue(done)

        # Only 2 tickets total (outside.py + npm test), NOT inside.py!
        tickets = self.board.approvals.list(session_id=sid)
        self.assertEqual(len(tickets), 2)
        sent = [json.loads(line) for line in rpc_log.read_text(encoding='utf-8').splitlines()]
        replies = {m['id']: m['result'] for m in sent if 'result' in m}
        self.assertEqual(replies[201], {'decision': 'accept'})
        self.assertEqual(replies[202], {'decision': 'accept'})
        self.assertEqual(replies[203], {'decision': 'accept'})

    def test_codex_untrusted_rejected_automatically_degrades_to_on_request_read_only(self):
        sid = self.register_session('88888888-8888-4888-8888-888888888888', provider='codex', origin='cli', endpoint='codex_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'codex_cli': 'ask'}})

        rpc_log = self.root / 'codex_deg.jsonl'
        fake_codex = _make_exec(
            self.root / 'fake_codex_deg.py',
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'log = open({str(rpc_log)!r}, "w", encoding="utf-8")\n'
            f'for raw in sys.stdin:\n'
            f'    msg = json.loads(raw)\n'
            f'    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()\n'
            f'    m, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {{}}\n'
            f'    if m == "initialize":\n'
            f'        print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)\n'
            f'    elif m == "thread/resume":\n'
            f'        if params.get("approvalPolicy") == "untrusted":\n'
            f'            print(json.dumps({{"id": rid, "error": {{"code": -32602, "message": "unsupported approvalPolicy: untrusted"}}}}), flush=True)\n'
            f'        else:\n'
            f'            print(json.dumps({{"id": rid, "result": {{"thread": {{"id": {sid!r}}}}}}}), flush=True)\n'
            f'    elif m == "turn/start":\n'
            f'        print(json.dumps({{"id": rid, "result": {{"turn": {{"id": "t-deg-1"}}}}}}), flush=True)\n'
            f'        print(json.dumps({{"method": "turn/completed", "params": {{"threadId": {sid!r}, "turn": {{"id": "t-deg-1", "status": "completed"}}}}}}), flush=True)\n'
            f'        break\n',
        )

        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            st_f, _ = self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '测试降级',
                'client_request_id': 'req-codex-deg-1',
            })
            self.assertEqual(st_f, 202)
            done = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('status') == 'completed')
            self.assertTrue(done)
            _, fstate = self.req('GET', f'/api/sessions/{sid}/followup')

        self.assertIn('降级', fstate['followup'].get('degrade_notice') or '')
        sent = [json.loads(line) for line in rpc_log.read_text(encoding='utf-8').splitlines()]
        resumes = [m['params'] for m in sent if m.get('method') == 'thread/resume']
        self.assertEqual(len(resumes), 2)
        self.assertEqual((resumes[0]['approvalPolicy'], resumes[0]['sandbox']), ('untrusted', 'workspace-write'))
        self.assertEqual((resumes[1]['approvalPolicy'], resumes[1]['sandbox']), ('on-request', 'read-only'))
        turn_start = next(m['params'] for m in sent if m.get('method') == 'turn/start')
        self.assertEqual(turn_start['approvalPolicy'], 'on-request')
        self.assertEqual(turn_start['sandboxPolicy']['type'], 'readOnly')

    def test_codex_permissions_grant_and_deny_and_stop(self):
        sid = self.register_session('89898989-8989-4898-8898-898989898989', provider='codex', origin='cli', endpoint='codex_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'codex_cli': 'ask'}})

        rpc_log = self.root / 'codex_perm_stop.jsonl'
        fake_codex = _make_exec(
            self.root / 'fake_codex_perm_stop.py',
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'log = open({str(rpc_log)!r}, "w", encoding="utf-8")\n'
            f'def rd():\n'
            f'    line = sys.stdin.readline()\n'
            f'    if not line: return None\n'
            f'    msg = json.loads(line)\n'
            f'    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()\n'
            f'    return msg\n'
            f'while True:\n'
            f'    msg = rd()\n'
            f'    if msg is None: break\n'
            f'    m, rid = msg.get("method"), msg.get("id")\n'
            f'    if m == "initialize":\n'
            f'        print(json.dumps({{"id": rid, "result": {{}}}}), flush=True)\n'
            f'    elif m == "thread/resume":\n'
            f'        print(json.dumps({{"id": rid, "result": {{"thread": {{"id": {sid!r}}}}}}}), flush=True)\n'
            f'    elif m == "turn/start":\n'
            f'        print(json.dumps({{"id": rid, "result": {{"turn": {{"id": "t-ps-1"}}}}}}), flush=True)\n'
            f'        print(json.dumps({{"id": 301, "method": "item/permissions/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ps-1", "reason": "需要联网", "permissions": {{"network": True}}}}}}), flush=True)\n'
            f'        rd()\n'
            f'        print(json.dumps({{"id": 302, "method": "item/commandExecution/requestApproval",\n'
            f'            "params": {{"threadId": {sid!r}, "turnId": "t-ps-1", "itemId": "cmd-stop",\n'
            f'                "command": "curl https://example.com", "cwd": {str(self.workspace)!r}}}}}), flush=True)\n'
            f'        rd()\n'
            f'        # Wait for turn/interrupt\n'
            f'        while True:\n'
            f'            nxt = rd()\n'
            f'            if nxt is None: break\n'
            f'            if nxt.get("method") == "turn/interrupt":\n'
            f'                print(json.dumps({{"id": nxt["id"], "result": {{}}}}), flush=True)\n'
            f'                print(json.dumps({{"method": "turn/completed", "params": {{"threadId": {sid!r}, "turn": {{"id": "t-ps-1", "status": "interrupted"}}}}}}), flush=True)\n'
            f'                break\n'
            f'        break\n',
        )
        with patch.object(app_server_bridge, 'resolve_codex_cli', return_value=str(fake_codex)):
            self.assertEqual(self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '权限与拒绝停止测试',
                'client_request_id': 'req-codex-ps-1',
            })[0], 202)
            t_perm = _wait_until(lambda: next(
                (t for t in self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] if t['kind'] == 'permission_grant'),
                None,
            ))
            self.assertIsNotNone(t_perm)
            self.assertEqual(self.req('POST', f"/api/approvals/{t_perm['id']}/decide", {'decision': 'allow_session'})[0], 200)

            t_cmd = _wait_until(lambda: next(
                (t for t in self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] if 'curl' in t['title']),
                None,
            ))
            self.assertIsNotNone(t_cmd)
            self.assertEqual(self.req('POST', f"/api/approvals/{t_cmd['id']}/decide", {'decision': 'deny_and_stop'})[0], 200)
            stopped = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('stopped'))
            self.assertTrue(stopped)

        sent = [json.loads(line) for line in rpc_log.read_text(encoding='utf-8').splitlines()]
        replies = {m['id']: m['result'] for m in sent if 'result' in m}
        self.assertEqual(replies[301], {'permissions': {'network': True}, 'scope': 'session'})
        self.assertEqual(replies[302], {'decision': 'cancel'})
        self.assertTrue(any(m.get('method') == 'turn/interrupt' for m in sent))


class AntigravityAcpIntegrationTests(_BoardTestBase):
    def _write_fake_agy_acp(self, path, *, mode_log, resume_ok=True, new_id='bbbb1111-2222-4333-8444-555555555555', ask_permission=False):
        return _make_exec(
            path,
            f'#!/usr/bin/env python3\n'
            f'import json, sys\n'
            f'log = open({str(mode_log)!r}, "w", encoding="utf-8")\n'
            f'log.write(json.dumps({{"argv": sys.argv[1:]}}) + "\\n"); log.flush()\n'
            f'cur_sid = None\n'
            f'for raw in sys.stdin:\n'
            f'    msg = json.loads(raw)\n'
            f'    log.write(json.dumps(msg, ensure_ascii=False) + "\\n"); log.flush()\n'
            f'    m, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {{}}\n'
            f'    if m == "initialize":\n'
            f'        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{\n'
            f'            "agentCapabilities": {{"loadSession": True, "sessionCapabilities": {{"resume": {{}}, "additionalDirectories": {{}}}}}}\n'
            f'        }}}}), flush=True)\n'
            f'    elif m in ("session/resume", "session/load"):\n'
            f'        if {resume_ok!r}:\n'
            f'            cur_sid = params["sessionId"]\n'
            f'            print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{\n'
            f'                "sessionId": cur_sid,\n'
            f'                "modes": {{"availableModes": [{{"id": "default"}}, {{"id": "accept-edits"}}]}},\n'
            f'                "models": {{"currentModelId": "gemini-4-neon-high"}}\n'
            f'            }}}}), flush=True)\n'
            f'        else:\n'
            f'            print(json.dumps({{"jsonrpc": "2.0", "id": rid, "error": {{"code": -32001, "message": "legacy session cannot resume"}}}}), flush=True)\n'
            f'    elif m == "session/new":\n'
            f'        cur_sid = {new_id!r}\n'
            f'        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{\n'
            f'            "sessionId": cur_sid,\n'
            f'            "modes": {{"availableModes": [{{"id": "default"}}, {{"id": "accept-edits"}}]}},\n'
            f'            "models": {{"currentModelId": "gemini-4-neon-high"}}\n'
            f'        }}}}), flush=True)\n'
            f'    elif m in ("session/set_mode", "session/set_model", "session/set_config_option"):\n'
            f'        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{}}}}), flush=True)\n'
            f'    elif m == "session/prompt":\n'
            f'        if {ask_permission!r}:\n'
            f'            print(json.dumps({{"jsonrpc": "2.0", "id": "perm-1", "method": "session/request_permission", "params": {{\n'
            f'                "sessionId": cur_sid,\n'
            f'                "toolCall": {{"toolCallId": "tc-1", "name": "run_command", "kind": "execute", "title": "echo 42",\n'
            f'                    "rawInput": {{"CommandLine": "echo 42", "toolSummary": "Print 42"}}}},\n'
            f'                "options": [{{"optionId": "allow", "name": "Allow", "kind": "allow_once"}},\n'
            f'                            {{"optionId": "deny", "name": "Deny", "kind": "reject_once"}}]\n'
            f'            }}}}), flush=True)\n'
            f'            perm_reply = json.loads(sys.stdin.readline())\n'
            f'            log.write(json.dumps(perm_reply, ensure_ascii=False) + "\\n"); log.flush()\n'
            f'        print(json.dumps({{"jsonrpc": "2.0", "method": "session/update", "params": {{\n'
            f'            "sessionId": cur_sid,\n'
            f'            "update": {{"sessionUpdate": "agent_message_chunk", "content": {{"type": "text", "text": "ACP 已完成"}}}}\n'
            f'        }}}}), flush=True)\n'
            f'        print(json.dumps({{"jsonrpc": "2.0", "id": rid, "result": {{"stopReason": "end_turn"}}}}), flush=True)\n',
        )

    def test_is_cli_runner_recognizes_acp_turn_runner(self):
        runner = agy_acp.AcpTurnRunner(
            root_session_id='s1', cwd=str(self.workspace), prompt='hi', command=['true'],
        )
        self.assertTrue(_is_cli_runner(runner))

    def test_antigravity_turns_uses_acp_runner_with_permissions_and_resume_fallback_binding(self):
        native_id = 'aaaa1111-2222-4333-8444-555555555555'
        fallback_child = 'bbbb1111-2222-4333-8444-555555555555'
        sid = self.register_session(native_id, provider='antigravity', native_id=native_id, origin='cli', endpoint='antigravity_cli')
        self.req('PUT', '/api/permissions', {'tiers': {'antigravity_cli': 'ask'}})

        acp_log = self.root / 'agy_acp.jsonl'
        fake_agy = self._write_fake_agy_acp(
            self.root / 'fake_agy.py',
            mode_log=acp_log,
            resume_ok=False,  # force resume fallback -> session/new -> bind_child!
            new_id=fallback_child,
            ask_permission=True,
        )

        with patch.object(antigravity_launch, 'resolve_agy', return_value=str(fake_agy)):
            st_f, res = self.req('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '在 ACP 模式下跑命令',
                'client_request_id': 'req-agy-acp-1',
            })
            self.assertEqual((st_f, res['queued']), (202, False))

            # Verify active runner IS AcpTurnRunner
            with self.board.lock:
                bridge = self.board.followups[sid]['bridge']
            self.assertIsInstance(bridge, agy_acp.AcpTurnRunner)

            # Wait for ACP permission ticket in /api/approvals -> approve via HTTP!
            ticket = _wait_until(lambda: (self.req('GET', f'/api/approvals?session_id={sid}&state=pending')[1]['approvals'] or [None])[0])
            self.assertIsNotNone(ticket)
            self.assertEqual(ticket['channel'], 'agy_acp')
            self.assertEqual(ticket['endpoint'], 'antigravity_cli')
            self.assertEqual(ticket['detail']['command'], 'echo 42')
            st_dec, dec = self.req('POST', f"/api/approvals/{ticket['id']}/decide", {'decision': 'allow_once'})
            self.assertEqual((st_dec, dec['delivered']), (200, True))

            done = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('status') == 'completed')
            self.assertTrue(done)

        # Verify resume fallback bound child continuation without splitting sidebar!
        cont = cli_continuations.get(sid)
        self.assertIsNotNone(cont)
        self.assertEqual(cont['active_cli_id'], fallback_child)
        _, listing = self.req('GET', '/api/sessions')
        self.assertEqual([s['session_id'] for s in listing['sessions']], [sid])
        self.assertTrue(listing['sessions'][0]['has_cli_continuation'])

        # Verify ACP received 'default' mode and handoff fallback prompt
        records = [json.loads(line) for line in acp_log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(records[0]['argv'], ['acp'])
        set_mode = next(r['params'] for r in records if r.get('method') == 'session/set_mode')
        self.assertEqual(set_mode['modeId'], 'default')
        prompt_req = next(r['params'] for r in records if r.get('method') == 'session/prompt')
        self.assertIn('<session-board-context-handoff>', prompt_req['prompt'][0]['text'])

    def test_antigravity_new_cli_session_uses_acp_runner_and_read_only_rejects_tools(self):
        antigravity_state.set_antigravity_transport_mode('cli', self.data)
        self.req('PUT', '/api/permissions', {'tiers': {'antigravity_cli': 'auto_edit'}})

        acp_log = self.root / 'agy_new_acp.jsonl'
        created_native = 'cccc1111-2222-4333-8444-555555555555'
        fake_agy = self._write_fake_agy_acp(
            self.root / 'fake_agy_new.py',
            mode_log=acp_log,
            resume_ok=True,
            new_id=created_native,
            ask_permission=False,
        )

        with patch.object(antigravity_launch, 'resolve_agy', return_value=str(fake_agy)):
            st_c, created = self.req('POST', '/api/threads', {
                'host': 'antigravity',
                'chat': True,
                'prompt': '新建 ACP 会话',
            })
            self.assertEqual(st_c, 201, created)
            self.assertFalse(created['pending'])
            sid = created['threadId']
            done = _wait_until(lambda: (self.req('GET', f'/api/sessions/{sid}/followup')[1]['followup'] or {}).get('status') == 'completed')
            self.assertTrue(done)

        records = [json.loads(line) for line in acp_log.read_text(encoding='utf-8').splitlines()]
        set_mode = next(r['params'] for r in records if r.get('method') == 'session/set_mode')
        self.assertEqual(set_mode['modeId'], 'accept-edits')

        # Verify read_only AcpTurnRunner rejects permission requests directly without opening any ticket
        ro_log = self.root / 'agy_ro_acp.jsonl'
        fake_agy_ro = self._write_fake_agy_acp(
            self.root / 'fake_agy_ro.py',
            mode_log=ro_log,
            resume_ok=True,
            new_id='dddd1111-2222-4333-8444-555555555555',
            ask_permission=True,
        )
        ro_done = threading.Event()
        runner = agy_acp.AcpTurnRunner(
            root_session_id='ro-sid',
            cwd=str(self.workspace),
            prompt='请只复述需求',
            tier=apolicy.TURBO,
            agy_bin=str(fake_agy_ro),
            store=self.board.approvals,
            read_only=True,
            on_change=lambda _sid, **vals: ro_done.set() if vals.get('status') in {'completed', 'failed'} else None,
        ).start()
        self.assertTrue(ro_done.wait(timeout=5.0))
        self.assertEqual(runner.tickets, [])
        ro_records = [json.loads(line) for line in ro_log.read_text(encoding='utf-8').splitlines()]
        # Never passes --dangerously-skip-permissions in read_only mode and uses default mode
        self.assertEqual(ro_records[0]['argv'], ['acp'])
        perm_reply = next(r['result'] for r in ro_records if r.get('id') == 'perm-1')
        self.assertEqual(perm_reply['outcome'], {'outcome': 'selected', 'optionId': 'deny'})


if __name__ == '__main__':
    unittest.main()


class ExternalBusinessHttpTests(_BoardTestBase):
    def test_external_create_decide_readback_and_terminal_conflict(self):
        sid = '53eac0f8-7e7a-4d3f-9c5d-7a4feeea35a3'
        self.register_session(sid, provider='codex')
        self.board.auth.enforce = False
        metadata = {'action_id': 'send', 'fingerprint': 'fp', 'version': 2, 'short_id': 'A1', 'platform': 'PersonalAI', 'nested': {'x': [1, 2]}}
        body = {'session_id': sid, 'title': '确认发送', 'metadata': metadata, 'options': [{'id': 'confirm', 'label': '确认'}, {'id': 'cancel', 'label': '取消'}]}
        self.assertEqual(self.req('POST', '/api/approvals', body, principal='remote_legacy')[0], 401)
        self.assertEqual(self.req('POST', '/api/approvals', body, principal='guest')[0], 403)
        self.assertEqual(self.req('GET', f'/api/sessions/{sid}/human-inputs', principal='remote_legacy')[0], 401)
        self.assertEqual(self.req('GET', f'/api/sessions/{sid}/human-inputs', principal='guest')[0], 403)
        for actor in ('browser', 'remote_device'):
            status, created = self.req('POST', '/api/approvals', body, principal='plugin')
            self.assertEqual(status, 201, created)
            tid = created['ticket_id']
            self.assertEqual(created['ticket']['id'], tid)
            status, sessions = self.req('GET', '/api/sessions', principal='plugin')
            rows = sessions.get('sessions', sessions.get('tasks', [])) if isinstance(sessions, dict) else sessions
            row = next(row for row in rows if row['session_id'] == sid)
            self.assertGreaterEqual(row['pending_approvals'], 1)
            self.assertFalse(row['needs_approval'])
            status, result = self.req('POST', f'/api/approvals/{tid}/decide', {'decision': 'confirm'}, principal=actor)
            self.assertEqual(status, 200, result)
            ticket = result['ticket']
            self.assertEqual(ticket['state'], 'decided')
            self.assertEqual(ticket['delivery'], 'recorded')
            self.assertTrue(ticket['decided_by'].get('principal') or ticket['decided_by'].get('device_id'))
            status, readback = self.req('GET', f'/api/approvals/{tid}', principal='plugin')
            self.assertEqual(readback['metadata'], metadata)
            self.assertEqual(readback['decided_by'], ticket['decided_by'])
            status, _ = self.req('POST', f'/api/approvals/{tid}/decide', {'decision': 'cancel'}, principal=actor)
            self.assertEqual(status, 409)
            self.assertEqual(self.req('GET', f'/api/approvals/{tid}', principal='plugin')[1]['decision'], 'confirm')
        status, created = self.req('POST', '/api/approvals', dict(body, expires_sec=0.001), principal='plugin')
        self.assertEqual(status, 201)
        time.sleep(0.01)
        self.assertEqual(self.req('POST', f"/api/approvals/{created['ticket_id']}/decide", {'decision': 'confirm'}, principal='browser')[0], 409)
