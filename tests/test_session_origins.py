"""Tests for session origin/endpoint classification (D12), persistence backfill,
G1 (Antigravity CLI/IDE routing), G3 (board App session -> CLI handoff), and C1 split."""
import http.client
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_hook_dispatch as agy_dispatch
import antigravity_sessions as agy_sessions
import antigravity_statusline
import claude_sessions
import claude_statusline
import cli_continuations
import cli_turn_runner
import confirmation_gate
import folder_picker
import observed_sessions
import session_hosts
from tatai import paths
from tatai.core import board as core_board
from tatai.core import dispatch as core_dispatch
from tatai.core import watchers as core_watchers
from tatai.core.approvals import model as approval_model
from tatai.core.followup_state import pending_cli_followups
from tatai.hosts import origins
from tatai.hosts.antigravity import app as antigravity_app
from tatai.hosts.antigravity import state as antigravity_state
from tatai.hosts.antigravity import watch as antigravity_watch
from tatai.hosts.claude import metadata as claude_metadata
from tatai.hosts.codex import transcript as codex_transcript
from tatai.web import handler as web_handler


def _write_jsonl(path, records):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records), encoding='utf-8')


class SessionOriginClassificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_vocabulary_aligns_strictly_with_approvals_model(self):
        self.assertEqual(origins.ENDPOINTS, approval_model.ENDPOINTS)
        self.assertEqual(origins.ORIGINS, ('app', 'cli', 'sdk', 'board'))
        self.assertEqual(set(origins.ENDPOINT_PROVIDER), set(approval_model.ENDPOINTS))

    def test_codex_origin_classification_and_rollout_probe(self):
        self.assertEqual(
            origins.classify_codex(originator='Codex Desktop'),
            {'origin': 'app', 'endpoint': 'codex_app', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_codex(source='vscode'),
            {'origin': 'app', 'endpoint': 'codex_app', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_codex(created_by_board=True, originator='Codex Desktop'),
            {'origin': 'board', 'endpoint': 'codex_cli', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_codex(originator='codex-session-board', source='vscode'),
            {'origin': 'board', 'endpoint': 'codex_cli', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_codex(originator='codex_exec'),
            {'origin': 'sdk', 'endpoint': 'codex_cli', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_codex(originator='codex_cli_rs', source='cli'),
            {'origin': 'cli', 'endpoint': 'codex_cli', 'sub_origin': None},
        )

        # Subagent session_meta is skipped when reading rollout_path
        rollout = self.root / 'rollout.jsonl'
        _write_jsonl(rollout, [
            {'type': 'session_meta', 'payload': {'thread_source': 'subagent', 'originator': 'Codex Desktop'}},
            {'type': 'session_meta', 'payload': {'originator': 'codex_exec', 'source': 'exec'}},
        ])
        res = origins.resolve_session_origin({'provider': 'codex'}, rollout_path=rollout)
        self.assertEqual(res, {'origin': 'sdk', 'endpoint': 'codex_cli', 'sub_origin': None})

    def test_claude_origin_classification_and_transcript_first_entrypoint(self):
        self.assertEqual(
            origins.classify_claude(desktop_local_id='local_123'),
            {'origin': 'app', 'endpoint': 'claude_app', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_claude(entrypoint='claude-desktop'),
            {'origin': 'app', 'endpoint': 'claude_app', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_claude(created_by_board=True, entrypoint='sdk-cli'),
            {'origin': 'board', 'endpoint': 'claude_cli', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_claude(created_by_board=False, entrypoint='sdk-cli'),
            {'origin': 'sdk', 'endpoint': 'claude_cli', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_claude(entrypoint='cli'),
            {'origin': 'cli', 'endpoint': 'claude_cli', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_claude(),
            {'origin': 'cli', 'endpoint': 'claude_cli', 'sub_origin': None},
        )

        # First non-sidechain entrypoint wins even if a later turn resumed via CLI
        transcript = self.root / 'claude.jsonl'
        _write_jsonl(transcript, [
            {'type': 'user', 'isSidechain': True, 'entrypoint': 'cli'},
            {'type': 'user', 'entrypoint': 'claude-desktop', 'message': {'role': 'user', 'content': 'hi'}},
            {'type': 'user', 'entrypoint': 'cli', 'message': {'role': 'user', 'content': 'later in terminal'}},
        ])
        self.assertEqual(origins.read_claude_first_entrypoint(transcript), 'claude-desktop')
        res = origins.resolve_session_origin({'provider': 'claude'}, transcript_path=transcript)
        self.assertEqual(res, {'origin': 'app', 'endpoint': 'claude_app', 'sub_origin': None})

    def test_antigravity_and_trae_origin_classification(self):
        cli_path = self.root / '.gemini' / 'antigravity-cli' / 'brain' / 'u1' / '.system_generated' / 'logs' / 'transcript.jsonl'
        app_path = self.root / '.gemini' / 'antigravity' / 'brain' / 'u2' / '.system_generated' / 'logs' / 'transcript.jsonl'
        ide_path = self.root / '.gemini' / 'antigravity-ide' / 'brain' / 'u3' / '.system_generated' / 'logs' / 'transcript.jsonl'

        self.assertEqual(
            origins.classify_antigravity(transcript_path=cli_path, created_by_board=False),
            {'origin': 'cli', 'endpoint': 'antigravity_cli', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_antigravity(transcript_path=cli_path, created_by_board=True),
            {'origin': 'board', 'endpoint': 'antigravity_cli', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_antigravity(launch_transport='app_sidecar', created_by_board=True),
            {'origin': 'board', 'endpoint': 'antigravity_app', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_antigravity(transcript_path=app_path, created_by_board=False),
            {'origin': 'app', 'endpoint': 'antigravity_app', 'sub_origin': None},
        )
        self.assertEqual(
            origins.classify_antigravity(transcript_path=ide_path, created_by_board=False),
            {'origin': 'app', 'endpoint': 'antigravity_app', 'sub_origin': 'ide'},
        )
        # Legacy created_by_board without CLI path conservatively stays antigravity_app (G3 safe)
        self.assertEqual(
            origins.classify_antigravity(created_by_board=True),
            {'origin': 'board', 'endpoint': 'antigravity_app', 'sub_origin': None},
        )
        # TRAE is fixed
        self.assertEqual(
            origins.resolve_session_origin({'provider': 'trae', 'created_by_board': True, 'origin': 'cli'}),
            {'origin': 'app', 'endpoint': 'trae', 'sub_origin': None},
        )

    def test_observed_sessions_persists_and_backfills_legacy_records(self):
        path = self.root / 'observed-sessions.json'
        legacy = {
            'version': 1,
            'sessions': {
                '01a1bf0d-720f-7763-b544-b8daa71b4001': {
                    'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4001',
                    'provider': 'codex', 'status': 'completed', 'updated_at': 10,
                },
                '01a1bf0d-720f-7763-b544-b8daa71b4002': {
                    'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4002',
                    'provider': 'codex', 'status': 'completed', 'updated_at': 10, 'created_by_board': True,
                },
                '01a1bf0d-720f-7763-b544-b8daa71b4003': {
                    'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4003',
                    'provider': 'claude', 'status': 'completed', 'updated_at': 10, 'desktop_local_id': 'local_xyz',
                },
                '01a1bf0d-720f-7763-b544-b8daa71b4004': {
                    'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4004',
                    'provider': 'claude', 'status': 'completed', 'updated_at': 10, 'created_by_board': True,
                },
                '01a1bf0d-720f-7763-b544-b8daa71b4005': {
                    'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4005',
                    'provider': 'claude', 'status': 'completed', 'updated_at': 10,
                },
                '01a1bf0d-720f-7763-b544-b8daa71b4006': {
                    'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4006',
                    'provider': 'antigravity', 'status': 'completed', 'updated_at': 10,
                    'origin': 'cli', 'endpoint': 'antigravity_cli',
                },
                '01a1bf0d-720f-7763-b544-b8daa71b4007': {
                    'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4007',
                    'provider': 'antigravity', 'status': 'completed', 'updated_at': 10,
                    'origin': 'app', 'endpoint': 'antigravity_app', 'sub_origin': 'ide',
                },
                '01a1bf0d-720f-7763-b544-b8daa71b4008': {
                    'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4008',
                    'provider': 'trae', 'status': 'completed', 'updated_at': 10,
                },
            },
        }
        path.write_text(json.dumps(legacy), encoding='utf-8')
        loaded = observed_sessions.read(path, restoring=True)
        self.assertEqual((loaded['01a1bf0d-720f-7763-b544-b8daa71b4001']['origin'], loaded['01a1bf0d-720f-7763-b544-b8daa71b4001']['endpoint']), ('app', 'codex_app'))
        self.assertEqual((loaded['01a1bf0d-720f-7763-b544-b8daa71b4002']['origin'], loaded['01a1bf0d-720f-7763-b544-b8daa71b4002']['endpoint']), ('board', 'codex_cli'))
        self.assertEqual((loaded['01a1bf0d-720f-7763-b544-b8daa71b4003']['origin'], loaded['01a1bf0d-720f-7763-b544-b8daa71b4003']['endpoint']), ('app', 'claude_app'))
        self.assertEqual((loaded['01a1bf0d-720f-7763-b544-b8daa71b4004']['origin'], loaded['01a1bf0d-720f-7763-b544-b8daa71b4004']['endpoint']), ('board', 'claude_cli'))
        self.assertEqual((loaded['01a1bf0d-720f-7763-b544-b8daa71b4005']['origin'], loaded['01a1bf0d-720f-7763-b544-b8daa71b4005']['endpoint']), ('cli', 'claude_cli'))
        self.assertEqual((loaded['01a1bf0d-720f-7763-b544-b8daa71b4006']['origin'], loaded['01a1bf0d-720f-7763-b544-b8daa71b4006']['endpoint']), ('cli', 'antigravity_cli'))
        self.assertEqual(loaded['01a1bf0d-720f-7763-b544-b8daa71b4007']['sub_origin'], 'ide')
        self.assertEqual((loaded['01a1bf0d-720f-7763-b544-b8daa71b4008']['origin'], loaded['01a1bf0d-720f-7763-b544-b8daa71b4008']['endpoint']), ('app', 'trae'))

        # Invalid/cross-provider origin pairs are sanitized on upsert
        bad_row = {
            'session_id': '01a1bf0d-720f-7763-b544-b8daa71b4009',
            'provider': 'claude', 'status': 'completed', 'updated_at': 12,
            'origin': 'bogus', 'endpoint': 'codex_app', 'sub_origin': 'evil',
        }
        observed_sessions.upsert(path, [bad_row])
        after = observed_sessions.read(path)
        sanitized = after['01a1bf0d-720f-7763-b544-b8daa71b4009']
        self.assertEqual((sanitized['origin'], sanitized['endpoint']), ('cli', 'claude_cli'))
        self.assertNotIn('sub_origin', sanitized)

    def test_claude_metadata_refresh_upgrades_origin_and_codex_transcript_sets_origin(self):
        board = SimpleNamespace(
            lock=threading.RLock(),
            transcript_lock=threading.RLock(),
            sessions={},
            transcripts={},
            rollout_paths={},
        )
        claude_native = '11111111-1111-4111-8111-111111111111'
        board.sessions['c1'] = {
            'session_id': 'c1', 'provider': 'claude', 'native_session_id': claude_native,
            'origin': 'cli', 'endpoint': 'claude_cli',
        }
        changed = claude_metadata.apply_claude_metadata(board, {claude_native: {'desktop_local_id': 'local_99'}})
        self.assertTrue(changed)
        self.assertEqual((board.sessions['c1']['origin'], board.sessions['c1']['endpoint']), ('app', 'claude_app'))

        codex_sid = '01a1bf0d-720f-7763-b544-b8daa71b4099'
        rpath = self.root / f'rollout-{codex_sid}.jsonl'
        _write_jsonl(rpath, [
            {'type': 'session_meta', 'timestamp': '2026-11-22T01:00:00Z',
             'payload': {'id': codex_sid, 'originator': 'codex_cli_rs', 'source': 'cli'}},
            {'type': 'response_item', 'timestamp': '2026-11-22T01:00:01Z',
             'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'hello'}]}},
        ])
        board.sessions[codex_sid] = {'session_id': codex_sid, 'provider': 'codex', 'status': 'completed'}
        board.rollout_paths[codex_sid] = rpath
        with patch.object(cli_continuations, 'get', return_value=None):
            codex_transcript._read_codex_transcript(board, codex_sid)
        self.assertEqual((board.sessions[codex_sid]['origin'], board.sessions[codex_sid]['endpoint']), ('cli', 'codex_cli'))


class AntigravityRoutingG1G3AndC1HttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.gemini = self.root / 'gemini'
        self.gemini.mkdir()
        self.workspace = self.root / 'proj'
        self.workspace.mkdir()
        self.claude_projects = self.root / '.claude' / 'projects'
        self.codex_sessions = self.root / '.codex' / 'sessions'

        allow_roots = agy_dispatch.allowed_brain_roots(self.gemini)
        patches = [
            patch.object(paths, 'DATA_DIR', self.data),
            patch.object(paths, 'SESSIONS_DIR', self.codex_sessions),
            patch.object(paths, 'CLAUDE_USAGE_PATH', self.data / 'claude-plan-usage.json'),
            patch.object(paths, 'ANTIGRAVITY_USAGE_PATH', self.data / 'antigravity-plan-usage.json'),
            patch.object(paths, 'READ_MARKERS_FILE', self.data / 'read-markers.json'),
            patch.object(paths, 'ARCHIVED_FILE', self.data / 'archived.json'),
            patch.object(paths, 'FOLLOWUP_REQUESTS_FILE', self.data / 'followup-requests.json'),
            patch.object(paths, 'CREATED_THREADS_FILE', self.data / 'created-threads.json'),
            patch.object(paths, 'UPLOADS_DIR', self.data / 'uploads'),
            patch.object(paths, 'DRAFTS_DIR', self.data / 'uploads/.drafts'),
            patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False),
            patch.object(claude_statusline, 'trigger_background_sample', return_value=False),
            patch.object(antigravity_statusline, 'trigger_background_sample', return_value=False),
            patch.object(session_hosts, 'DATA_DIR', self.data),
            patch.object(session_hosts, 'DB', self.data / 'session-hosts.sqlite3'),
            patch.object(confirmation_gate, 'DATA_DIR', self.data),
            patch.object(confirmation_gate, 'SETTINGS_FILE', self.data / 'confirmation-settings.json'),
            patch.object(confirmation_gate, 'PENDING_FILE', self.data / 'confirmation-pending.json'),
            patch.object(confirmation_gate, 'LOCK_FILE', self.data / '.confirmation.lock'),
            patch.object(agy_sessions, 'GEMINI_HOME', self.gemini),
            patch.object(agy_dispatch, 'allowed_brain_roots', return_value=allow_roots),
            patch.object(claude_sessions, 'PROJECTS_DIR', self.claude_projects),
            patch.object(folder_picker, 'HOME', self.root),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with agy_sessions._lock:
            agy_sessions._paths.clear()
        self.addCleanup(lambda: agy_sessions._paths.clear())

        # Default transport mode is 'app' (file absent)
        self.board = core_board.Board(('127.0.0.1', 0), web_handler.Handler)
        self.port = self.board.server_address[1]
        self.origin = f'http://127.0.0.1:{self.port}'
        (self.data / 'token').write_text(self.board.token, encoding='utf-8')
        p_port = patch.object(paths, 'PORT', self.port)
        p_port.start()
        self.addCleanup(p_port.stop)
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.board.server_close)
        self.addCleanup(self.board.shutdown)

    def browser(self, method, path, body=None):
        headers = {'Host': f'127.0.0.1:{self.port}', 'User-Agent': 'Mozilla/5.0 TestBrowser'}
        if method in {'POST', 'PUT'}:
            headers['Origin'] = self.origin
            headers['Content-Type'] = 'application/json'
        raw = json.dumps(body).encode() if body is not None else None
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data.startswith(b'{') else data)
        finally:
            conn.close()

    def agy_hook(self, event_name, native_id, **extra):
        payload = {
            'hookEventName': event_name,
            'conversationId': native_id,
            'workspacePaths': [str(self.workspace)],
            'cwd': str(self.workspace),
            'lastUserInput': '<USER_REQUEST>\n命令行任务\n</USER_REQUEST>',
            **extra,
        }
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/internal/antigravity-hooks', json.dumps(payload).encode(),
                         {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
            resp = conn.getresponse()
            body = json.loads(resp.read())
            self.assertEqual(resp.status, 200, body)
            return body
        finally:
            conn.close()

    def _write_agy_transcript(self, app_dir, native_id, rows):
        path = self.gemini / app_dir / 'brain' / native_id / '.system_generated' / 'logs' / 'transcript_full.jsonl'
        _write_jsonl(path, rows)
        return path

    def test_g1_cli_session_uses_cli_resume_with_model_and_effort_even_in_default_app_mode(self):
        self.assertEqual(antigravity_state.get_antigravity_transport_mode(self.data), 'app')
        cli_native = '11111111-2222-4333-8444-555555555501'
        tpath = self._write_agy_transcript('antigravity-cli', cli_native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n终端 agy 任务\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T01:00:05Z', 'content': '已完成第一步'},
        ])

        sid = self.agy_hook('PreInvocation', cli_native, invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.agy_hook('Stop', cli_native, executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        _, listing = self.browser('GET', '/api/sessions')
        row = next(item for item in listing['sessions'] if item['session_id'] == sid)
        self.assertEqual(row['origin'], 'cli')
        self.assertEqual(row['endpoint'], 'antigravity_cli')
        self.assertEqual(row['effective_transport'], 'cli')

        captured = {}

        def fake_build(cwd, prompt, **kw):
            captured.update(cwd=cwd, prompt=prompt, **kw)
            return ['/tmp/fake-agy', '--conversation', str(kw.get('target_native_id')), f'--prompt={prompt}']

        class FakeRunner:
            def __init__(self, provider, **kw):
                self.provider = provider
                self.root_session_id = kw['root_session_id']
                self.native_session_id = kw.get('target_native_id')
                self.read_only = kw.get('read_only', False)
                self._on_change = kw['on_change']
                self._on_complete = kw['on_complete']
                self.turn_id = kw['turn_id']

            def start(self):
                self._on_change(self.root_session_id, status='running', turn_id=self.turn_id)
                self._on_complete(self)
                self._on_change(self.root_session_id, status='completed', turn_id=self.turn_id)

        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=fake_build), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeRunner):
            st, res = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '继续优化性能',
                'model': 'gemini-4-neon-xhigh',
                'effort': 'xhigh',
                'client_request_id': 'req_g1_cli_01',
            })
        self.assertEqual(st, 202, res)
        self.assertFalse(res['queued'])
        # Must use in-place CLI resume (--conversation <native>) with preserved model/effort
        self.assertEqual(captured['mode'], 'resume')
        self.assertEqual(captured['target_native_id'], cli_native)
        self.assertEqual(captured['model'], 'gemini-4-neon-xhigh')
        self.assertEqual(captured['effort'], 'xhigh')
        self.assertNotIn('<session-board-context-handoff>', captured['prompt'])
        # Must NEVER enqueue to desktop Sidecar queue!
        sidecar_job = antigravity_state.antigravity_sidecar(self.board).poll(wait_seconds=0.0)
        self.assertIsNone(sidecar_job)
        # In-place resume does not bind a child continuation
        self.assertIsNone(cli_continuations.get(sid))

    def test_g1_busy_cli_session_queues_and_confirmation_gate_stays_on_cli(self):
        self.assertEqual(antigravity_state.get_antigravity_transport_mode(self.data), 'app')
        cli_native = '11111111-2222-4333-8444-555555555502'
        tpath = self._write_agy_transcript('antigravity-cli', cli_native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\n运行中的命令行会话\n</USER_REQUEST>'},
        ])

        sid = self.agy_hook('PreInvocation', cli_native, invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.browser('PUT', f'/api/sessions/{sid}/confirmation', {'enabled': True})

        builds = []
        dispatched = threading.Event()

        def fake_build(cwd, prompt, **kw):
            builds.append({'prompt': prompt, **kw})
            return ['/tmp/fake-agy', f'--prompt={prompt}']

        class FakeRunner:
            def __init__(self, provider, **kw):
                self.root_session_id = kw['root_session_id']
                self.native_session_id = kw.get('target_native_id')
                self.read_only = kw.get('read_only', False)
                self._on_change = kw['on_change']
                self.turn_id = kw['turn_id']

            def start(self):
                self._on_change(self.root_session_id, status='completed', turn_id=self.turn_id)
                dispatched.set()

        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=fake_build), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeRunner):
            st, queued = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '重构模块',
                'model': 'gemini-4-carbon-high',
                'effort': 'high',
                'client_request_id': 'req_g1_busy_01',
            })
            self.assertEqual((st, queued['queued']), (202, True))
            _, f_wait = self.browser('GET', f'/api/sessions/{sid}/followup')
            self.assertNotEqual(f_wait['followup'].get('transport'), 'app_sidecar')
            self.assertEqual(f_wait['followup']['model'], 'gemini-4-carbon-high')
            self.assertEqual(f_wait['followup']['effort'], 'high')

            # Stop releases queued follow-up -> runs CLI resume (restating stage)
            self.agy_hook('Stop', cli_native, executionNum=1, fullyIdle=True, transcriptPath=str(tpath))
            self.assertTrue(dispatched.wait(timeout=2.0))
            self.assertEqual(len(builds), 1)
            self.assertEqual(builds[0]['mode'], 'resume')
            self.assertEqual(builds[0]['target_native_id'], cli_native)
            self.assertEqual(builds[0]['model'], 'gemini-4-carbon-high')
            self.assertEqual(builds[0]['effort'], 'high')

            # Confirm -> execution stage ALSO runs via CLI resume with saved model/effort (NEVER Sidecar!)
            dispatched.clear()
            st_c, _ = self.browser('POST', f'/api/sessions/{sid}/confirmation/resolve', {'decision': 'confirm'})
            self.assertEqual(st_c, 202)
            self.assertTrue(dispatched.wait(timeout=2.0))
            self.assertEqual(len(builds), 2)
            self.assertEqual(builds[1]['mode'], 'resume')
            self.assertEqual(builds[1]['target_native_id'], cli_native)
            self.assertEqual(builds[1]['model'], 'gemini-4-carbon-high')
            self.assertEqual(builds[1]['effort'], 'high')
            self.assertIsNone(antigravity_state.antigravity_sidecar(self.board).poll(wait_seconds=0.0))

    def test_g1_ide_session_routes_to_cli_handoff_in_default_app_mode(self):
        self.assertEqual(antigravity_state.get_antigravity_transport_mode(self.data), 'app')
        ide_native = '11111111-2222-4333-8444-555555555503'
        tpath = self._write_agy_transcript('antigravity-ide', ide_native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\nIDE 会话\n</USER_REQUEST>'},
        ])
        sid = self.agy_hook('PreInvocation', ide_native, invocationNum=1, transcriptPath=str(tpath))['session_id']
        self.agy_hook('Stop', ide_native, executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        _, listing = self.browser('GET', '/api/sessions')
        row = next(item for item in listing['sessions'] if item['session_id'] == sid)
        self.assertEqual(row['origin'], 'app')
        self.assertEqual(row['endpoint'], 'antigravity_app')
        self.assertEqual(row['sub_origin'], 'ide')
        self.assertEqual(row['effective_transport'], 'cli')

        captured = {}

        def fake_build(cwd, prompt, **kw):
            captured.update(prompt=prompt, **kw)
            return ['/tmp/fake-agy', f'--prompt={prompt}']

        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=fake_build), \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner_cls:
            st, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '补充 IDE 追问', 'model': 'gemini-4-argon-high', 'effort': 'medium',
                'client_request_id': 'req_g1_ide_01',
            })
        self.assertEqual(st, 202)
        runner_cls.return_value.start.assert_called_once()
        # IDE sessions are not CLI roots, so they cleanly handoff into CLI continuation
        self.assertEqual(captured['mode'], 'handoff')
        self.assertEqual(captured['model'], 'gemini-4-argon-high')
        self.assertEqual(captured['effort'], 'medium')
        self.assertIsNone(antigravity_state.antigravity_sidecar(self.board).poll(wait_seconds=0.0))

    def test_g3_app_sidecar_created_session_switched_to_cli_uses_handoff_not_resume(self):
        # 1. Create a board session via App Sidecar (`created_by_board=True`, `origin='board'`, `endpoint='antigravity_app'`)
        app_native = '22222222-3333-4444-8555-666666666601'
        tpath = self._write_agy_transcript('antigravity', app_native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\nApp 通道新建会话\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE',
             'created_at': '2026-11-22T01:00:05Z', 'content': '已在桌面端启动。'},
        ])
        launch_id = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeee0001'
        with self.board.lock:
            antigravity_state.antigravity_launches(self.board)[launch_id] = {
                'session_id': None, 'cwd': str(self.workspace), 'title': 'App 通道新建会话',
                'prompt': 'App 通道新建会话', 'launch_req_id': 'launch_001', 'transport': 'app_sidecar',
            }
        sid = antigravity_app._bind_antigravity_app_launch(self.board, launch_id, app_native)
        self.assertIsNotNone(sid)
        self.assertTrue(self.board.sessions[sid]['created_by_board'])
        self.assertEqual(self.board.sessions[sid]['origin'], 'board')
        self.assertEqual(self.board.sessions[sid]['endpoint'], 'antigravity_app')

        # Settle initial turn
        self.agy_hook('Stop', app_native, executionNum=1, fullyIdle=True, transcriptPath=str(tpath))

        # 2. Switch global transport mode to CLI and send a follow-up
        st_sw, _ = self.browser('POST', '/api/antigravity-transport', {'mode': 'cli'})
        self.assertEqual(st_sw, 200)

        captured = {}
        child_native = '22222222-3333-4444-8555-666666666699'

        def fake_build(cwd, prompt, **kw):
            captured.update(prompt=prompt, **kw)
            return ['/tmp/fake-agy', f'--prompt={prompt}']

        class FakeRunner:
            def __init__(self, provider, **kw):
                self.root_session_id = kw['root_session_id']
                self.native_session_id = None
                self.read_only = False
                self.latest_text = '通过 CLI handoff 续写完成'
                self._on_change = kw['on_change']
                self._on_session_id = kw['on_session_id']
                self._on_complete = kw['on_complete']
                self.turn_id = kw['turn_id']

            def start(self):
                self.native_session_id = child_native
                self._on_session_id(child_native, self)
                self._on_complete(self)
                self._on_change(self.root_session_id, status='completed', turn_id=self.turn_id)

        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=fake_build), \
                patch.object(cli_turn_runner, 'CliTurnRunner', FakeRunner):
            st_f, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '切到 CLI 通道继续', 'model': 'gemini-4-carbon-high', 'effort': 'high',
                'client_request_id': 'req_g3_handoff_1',
            })
        self.assertEqual(st_f, 202)
        # G3: MUST use handoff (NOT resume with desktop UUID!)
        self.assertEqual(captured['mode'], 'handoff')
        self.assertIsNone(captured['target_native_id'])
        self.assertIn('<session-board-context-handoff>', captured['prompt'])
        # Child continuation is bound and merged without creating a duplicate session
        cont = cli_continuations.get(sid)
        self.assertIsNotNone(cont)
        self.assertEqual(cont['active_cli_id'], child_native)
        _, listing = self.browser('GET', '/api/sessions')
        self.assertEqual([s['session_id'] for s in listing['sessions']], [sid])
        self.assertTrue(listing['sessions'][0]['has_cli_continuation'])

    def test_dispatch_defense_in_depth_redirects_sidecar_spec_for_cli_session(self):
        cli_native = '33333333-4444-4555-8666-777777777701'
        tpath = self._write_agy_transcript('antigravity-cli', cli_native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\nCLI 任务\n</USER_REQUEST>'},
        ])
        sid = session_hosts.register('antigravity', cli_native, str(self.workspace))
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'antigravity', 'native_session_id': cli_native,
                'cwd': str(self.workspace), 'status': 'completed', 'observed_by_board': True,
                'origin': 'cli', 'endpoint': 'antigravity_cli',
            }
            self.board.antigravity_transcripts[sid] = tpath
            pending_cli_followups(self.board)[sid] = {
                'provider': 'antigravity', 'transport': 'app_sidecar',
                'request_id': 'req_defense_01', 'prompt': 'wrapped', 'raw_prompt': '纯文本追问',
                'clean_prompt': '纯文本追问',
            }
        launched = []
        with patch.object(core_dispatch, 'launch_cli_followup_spec', side_effect=lambda b, s, sp: launched.append(sp)), \
                patch.object(core_dispatch, 'dispatch_antigravity_sidecar_followup', side_effect=AssertionError('must not use sidecar')):
            core_dispatch.dispatch_ready_cli_followups(self.board)
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0]['prompt'], '纯文本追问')
        self.assertNotIn('transport', launched[0])

    def test_c1_antigravity_watch_returns_dispatch_queued_and_core_watchers_triggers_dispatch(self):
        native_id = '44444444-5555-4666-8777-888888888801'
        tpath = self._write_agy_transcript('antigravity-cli', native_id, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT',
             'created_at': '2026-11-22T01:00:00Z', 'content': '<USER_REQUEST>\nC1 同步任务\n</USER_REQUEST>'},
        ])
        old_ts = time.time() - 30
        os.utime(tpath, (old_ts, old_ts))
        db_path = self.gemini / 'antigravity-cli' / 'conversation_summaries.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db_path)
        con.execute('''CREATE TABLE conversation_summaries (
            conversation_id TEXT, title TEXT, preview TEXT, step_count INT,
            last_modified_time TEXT, workspace_uris TEXT, status TEXT,
            agent_name TEXT, parent_conversation_id TEXT, nesting_depth INT,
            not_fully_idle INT, killed INT, last_user_input_time TEXT,
            last_user_input_step_index INT)''')
        con.execute('INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (
            native_id, 'C1 同步任务', '', 2, '2026-11-22 02:00:00+00:00',
            json.dumps([self.workspace.as_uri()]), 'CASCADE_RUN_STATUS_IDLE', '', '', 0, 0, 0,
            '2026-11-22 01:59:00+00:00', 0,
        ))
        con.commit()
        con.close()

        sid = session_hosts.register('antigravity', native_id, str(self.workspace))
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'antigravity', 'native_session_id': native_id,
                'title': 'C1 同步任务', 'cwd': str(self.workspace),
                'created_at': 10, 'updated_at': time.time() - 20, 'last_activity_at': time.time() - 20,
                'status': 'running', 'status_pending': False, 'observed_by_board': True,
            }
            pending_cli_followups(self.board)[sid] = {
                'provider': 'antigravity', 'request_id': 'req_c1_01', 'prompt': '排队追问',
            }

        # 1. Host watch module returns `(changed, dispatch_queued)` cleanly without dispatching itself
        changed, dispatch_queued = antigravity_watch.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
        self.assertTrue(changed)
        self.assertEqual(dispatch_queued, [sid])
        self.assertEqual(self.board.sessions[sid]['origin'], 'cli')
        self.assertEqual(self.board.sessions[sid]['endpoint'], 'antigravity_cli')
        self.assertIn(sid, pending_cli_followups(self.board))

        # 2. Core watchers module calls host watch and starts dispatch thread
        with self.board.lock:
            self.board.sessions[sid]['status'] = 'running'
            self.board.sessions[sid]['updated_at'] = time.time() - 20
        dispatched = threading.Event()
        with patch.object(core_watchers, 'dispatch_ready_cli_followups', side_effect=lambda b: dispatched.set()):
            res = core_watchers.sync_antigravity_sessions(self.board, gemini_home=self.gemini)
            self.assertTrue(res)
            self.assertTrue(dispatched.wait(timeout=2.0))

    def test_get_api_sessions_returns_origin_endpoint_and_effective_transport_for_all_seven_endpoints(self):
        now = time.time()
        # 1. codex_app (via rollout originator='Codex Desktop')
        codex_app_id = '01a1bf0d-720f-7763-b544-b8daa71b5001'
        r_app = self.codex_sessions / f'rollout-{codex_app_id}.jsonl'
        _write_jsonl(r_app, [{'type': 'session_meta', 'payload': {'originator': 'Codex Desktop', 'source': 'vscode'}}])
        # 2. codex_cli (via created_by_board)
        codex_cli_id = '01a1bf0d-720f-7763-b544-b8daa71b5002'
        # 3. claude_app (via hook entrypoint='claude-desktop')
        claude_app_native = '55555555-1111-4111-8111-111111111101'
        # 4. claude_cli (via hook entrypoint='sdk-cli' non-board -> origin='sdk')
        claude_sdk_native = '55555555-1111-4111-8111-111111111102'
        # 5. antigravity_app
        agy_app_native = '55555555-2222-4222-8222-222222222201'
        agy_app_path = self._write_agy_transcript('antigravity', agy_app_native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>app</USER_REQUEST>'},
        ])
        # 6. antigravity_cli
        agy_cli_native = '55555555-2222-4222-8222-222222222202'
        agy_cli_path = self._write_agy_transcript('antigravity-cli', agy_cli_native, [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'content': '<USER_REQUEST>cli</USER_REQUEST>'},
        ])
        # 7. trae
        trae_sid = session_hosts.register('trae', '0123456789abcdef01234567', str(self.workspace))

        claude_app_sid = session_hosts.register('claude', claude_app_native, str(self.workspace))
        claude_sdk_sid = session_hosts.register('claude', claude_sdk_native, str(self.workspace))
        agy_app_sid = self.agy_hook('PreInvocation', agy_app_native, invocationNum=1, transcriptPath=str(agy_app_path))['session_id']
        agy_cli_sid = self.agy_hook('PreInvocation', agy_cli_native, invocationNum=1, transcriptPath=str(agy_cli_path))['session_id']

        for native, ep in ((claude_app_native, 'claude-desktop'), (claude_sdk_native, 'sdk-cli')):
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            try:
                conn.request('POST', '/internal/claude-hooks', json.dumps({
                    'hook_event_name': 'UserPromptSubmit', 'session_id': native,
                    'cwd': str(self.workspace), 'prompt': 'hello', 'entrypoint': ep,
                }).encode(), {'Content-Type': 'application/json', 'X-Board-Token': self.board.token})
                self.assertEqual(conn.getresponse().status, 200)
            finally:
                conn.close()

        with self.board.lock:
            self.board.rollout_paths[codex_app_id] = r_app
            self.board.sessions[codex_app_id] = {
                'session_id': codex_app_id, 'provider': 'codex', 'title': 'Codex App',
                'created_at': now, 'updated_at': now, 'last_activity_at': now, 'status': 'completed', 'observed_by_board': True,
            }
            self.board.sessions[codex_cli_id] = {
                'session_id': codex_cli_id, 'provider': 'codex', 'title': 'Codex Board', 'created_by_board': True,
                'created_at': now, 'updated_at': now, 'last_activity_at': now, 'status': 'completed', 'observed_by_board': True,
            }
            self.board.sessions[trae_sid] = {
                'session_id': trae_sid, 'provider': 'trae', 'native_session_id': '0123456789abcdef01234567',
                'title': 'TRAE', 'created_at': now, 'updated_at': now, 'last_activity_at': now, 'status': 'completed', 'observed_by_board': True,
            }

        _, listing = self.browser('GET', '/api/sessions')
        by_sid = {row['session_id']: row for row in listing['sessions']}
        expected = {
            codex_app_id: ('app', 'codex_app', 'app_server'),
            codex_cli_id: ('board', 'codex_cli', 'app_server'),
            claude_app_sid: ('app', 'claude_app', 'cli'),
            claude_sdk_sid: ('sdk', 'claude_cli', 'cli'),
            agy_app_sid: ('app', 'antigravity_app', 'app'),
            agy_cli_sid: ('cli', 'antigravity_cli', 'cli'),
            trae_sid: ('app', 'trae', 'native_bridge'),
        }
        self.assertEqual(set(row['endpoint'] for row in by_sid.values()), set(approval_model.ENDPOINTS))
        for sid, (exp_origin, exp_endpoint, exp_transport) in expected.items():
            self.assertEqual(
                (by_sid[sid]['origin'], by_sid[sid]['endpoint'], by_sid[sid]['effective_transport']),
                (exp_origin, exp_endpoint, exp_transport),
                sid,
            )

    def test_g3_contrast_board_created_cli_session_still_uses_in_place_resume(self):
        # Board-created session via CLI channel (`origin='board'`, `endpoint='antigravity_cli'`) uses resume
        cli_native = '66666666-7777-4888-8999-aaaaaaaa0001'
        sid = session_hosts.register('antigravity', cli_native, str(self.workspace))
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'antigravity', 'native_session_id': cli_native,
                'cwd': str(self.workspace), 'status': 'completed', 'created_by_board': True,
                'observed_by_board': True, 'origin': 'board', 'endpoint': 'antigravity_cli',
                'created_at': 1, 'updated_at': 1, 'last_activity_at': 1,
            }
        captured = {}
        with patch.object(cli_turn_runner, 'build_antigravity_command', side_effect=lambda cwd, prompt, **kw: captured.update(kw) or ['/tmp/agy']), \
                patch.object(cli_turn_runner, 'CliTurnRunner') as runner_cls:
            st, _ = self.browser('POST', f'/api/sessions/{sid}/followup', {
                'prompt': '原地续写', 'client_request_id': 'req_g3_cli_resume',
            })
        self.assertEqual(st, 202)
        runner_cls.return_value.start.assert_called_once()
        self.assertEqual(captured['mode'], 'resume')
        self.assertEqual(captured['target_native_id'], cli_native)


if __name__ == '__main__':
    unittest.main()
