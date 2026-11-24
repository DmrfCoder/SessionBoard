"""CI compatibility replay test suite for all 7 Tatai v1.0 host endpoints (M5-2).

Replays 100% synthetic, sanitized contract fixtures under `tests/fixtures/replay/`
to validate:
- SemVer verified-range evaluation (supported / unverified / malformed / not_installed);
- Origin / endpoint / sub_origin classification across all 7 endpoints;
- Transcript parsing, unified `tool_steps`, image refs, token/model/effort stats;
- CLI forked/handoff child continuation splicing without sidebar duplication;
- Streaming runner & approval ticket extraction contracts (`codex app-server`,
  `claude -p --permission-prompt-tool stdio`, `agy acp`, Antigravity ProtoJSON hooks,
  and TRAE hook transcript recovery);
- Offline contract verification mode of `tools/weekly_host_smoke.py`.
"""
import io
import json
import os
from pathlib import Path
import plistlib
import queue
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / 'scripts'))

import antigravity_hook_dispatch  # noqa: E402
import antigravity_sessions  # noqa: E402
import app_server_bridge  # noqa: E402
import claude_sessions  # noqa: E402
import cli_continuations  # noqa: E402
import cli_turn_runner  # noqa: E402
import session_hosts  # noqa: E402
import trae_hook_dispatch  # noqa: E402
import trae_native_bridge  # noqa: E402
from tatai import paths  # noqa: E402
from tatai.core.approvals import ApprovalStore, model as amodel, policy as apolicy  # noqa: E402
from tatai.hosts.adapter import (  # noqa: E402
    STATUS_NOT_INSTALLED,
    STATUS_SUPPORTED,
    STATUS_UNVERIFIED,
    evaluate_version,
)
from tatai.hosts.antigravity import acp as agy_acp  # noqa: E402
from tatai.hosts.antigravity.transcript import read_antigravity_transcript  # noqa: E402
from tatai.hosts.claude.transcript import read_claude_transcript  # noqa: E402
from tatai.hosts.codex.transcript import _read_codex_transcript, rollout_time  # noqa: E402
from tatai.hosts.origins import (  # noqa: E402
    antigravity_transport_for_origin,
    apply_session_origin,
    resolve_session_origin,
)
from tatai.hosts.registry import HostRegistry  # noqa: E402
from tools import weekly_host_smoke  # noqa: E402

REPLAY_DIR = REPO_ROOT / 'tests' / 'fixtures' / 'replay'

PNG_1X1 = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0'
    b'\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82'
)


def _load_jsonl(rel_path):
    records = []
    for raw in (REPLAY_DIR / rel_path).read_text(encoding='utf-8').splitlines():
        if raw.strip():
            records.append(json.loads(raw))
    return records


class _FakeBoard:
    """Minimal in-memory board stub for transcript & splicing replay tests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.rollout_paths = {}
        self.transcripts = {}
        self.claude_transcripts = {}
        self.antigravity_transcripts = {}


class _QueueTextStream:
    """Line-oriented blocking stdout shim driven by a queue for runner replay tests."""

    def __init__(self):
        self._q = queue.Queue()

    def push_line(self, obj):
        text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        self._q.put(text.rstrip('\n') + '\n')

    def close_eof(self):
        self._q.put(None)

    def __iter__(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            yield item

    def readline(self):
        item = self._q.get()
        return '' if item is None else item

    def close(self):
        self._q.put(None)


class _CaptureStdin:
    """Thread-safe stdin shim capturing JSON lines written by a runner."""

    def __init__(self, on_write=None):
        self.lines = []
        self._on_write = on_write
        self.closed = False
        self._lock = threading.Lock()

    def write(self, data):
        text = data.decode('utf-8') if isinstance(data, bytes) else data
        with self._lock:
            for part in text.splitlines():
                if part.strip():
                    self.lines.append(part)
                    if self._on_write is not None:
                        self._on_write(part)
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class _FakeProcess:
    def __init__(self, stdin, stdout):
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = io.StringIO('')
        self.pid = 999999
        self._rc = None

    def finish(self, rc=0):
        self._rc = rc
        self.stdout.close_eof()

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        return 0 if self._rc is None else self._rc

    def terminate(self):
        self.finish(0)

    def kill(self):
        self.finish(-9)


class HostSemVerMatrixTests(unittest.TestCase):
    """Verify SemVer range checks, warnings, and malformed version tolerance for all 7 endpoints."""

    def test_all_seven_endpoints_version_ranges_and_malformed_tolerance(self):
        registry = HostRegistry()
        # (endpoint, in_range_ver, below_min_ver, above_max_ver)
        matrix = [
            ('codex_cli', 'codex-cli 0.167.0-alpha.3.2', 'codex-cli 0.99.9', 'codex-cli 2.0.0'),
            ('codex_app', '26.1103.60933', '24.999.0', '30.0.0'),
            ('claude_cli', '2.1.330 (Claude Code)', '1.99.0', '3.0.0'),
            ('claude_app', '6.28899.2', '0.99.0', '10.0.0'),
            ('antigravity_cli', 'agy 1.5.14', 'agy 0.99.9', 'agy 2.0.0'),
            ('antigravity_app', '2.34.0', '1.99.9', '3.0.0'),
        ]
        for ep, ok_ver, low_ver, high_ver in matrix:
            adapter = registry.for_endpoint(ep)
            vr = adapter.version_ranges[ep]
            self.assertIsNotNone(vr, ep)

            res_ok = evaluate_version(True, ok_ver, vr)
            self.assertEqual(res_ok['supported_status'], STATUS_SUPPORTED, (ep, res_ok))
            self.assertIsNone(res_ok['status_message'], ep)

            res_low = evaluate_version(True, low_ver, vr)
            self.assertEqual(res_low['supported_status'], STATUS_UNVERIFIED, (ep, res_low))
            self.assertTrue(res_low['status_message'], ep)

            res_high = evaluate_version(True, high_ver, vr)
            self.assertEqual(res_high['supported_status'], STATUS_UNVERIFIED, (ep, res_high))
            self.assertTrue(res_high['status_message'], ep)

            res_absent = evaluate_version(False, None, vr)
            self.assertEqual(res_absent['supported_status'], STATUS_NOT_INSTALLED, (ep, res_absent))

            for malformed in ('', '   ', 'nightly-dev', '???', 'vNext', None):
                res_bad = evaluate_version(True, malformed, vr)
                self.assertEqual(res_bad['supported_status'], STATUS_UNVERIFIED, (ep, malformed, res_bad))
                self.assertTrue(res_bad['status_message'], (ep, malformed))

        # TRAE verified range >= 3.0.0, < 10.0.0
        trae_adapter = registry.for_endpoint('trae')
        trae_vr = trae_adapter.version_ranges['trae']
        self.assertIsNotNone(trae_vr)
        res_trae_on = evaluate_version(True, '3.4.22', trae_vr)
        self.assertEqual(res_trae_on['supported_status'], STATUS_SUPPORTED)
        res_trae_low = evaluate_version(True, '2.99.0', trae_vr)
        self.assertEqual(res_trae_low['supported_status'], STATUS_UNVERIFIED)
        res_trae_off = evaluate_version(False, None, trae_vr)
        self.assertEqual(res_trae_off['supported_status'], STATUS_NOT_INSTALLED)

    def test_synthetic_registry_detection_covers_all_seven_endpoints(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        bin_dir = root / 'bin'
        apps_dir = root / 'Applications'
        bin_dir.mkdir()
        apps_dir.mkdir()

        for cli_name in ('codex', 'claude', 'agy'):
            cli_path = bin_dir / cli_name
            cli_path.write_text('#!/bin/sh\necho synthetic\n', encoding='utf-8')
            cli_path.chmod(0o755)

        bundles = {
            'Codex.app': '26.1103.60933',
            'Claude.app': '6.28899.2',
            'Antigravity.app': '2.34.0',
            'TRAE.app': '2.1.0',
        }
        for app_name, version in bundles.items():
            contents = apps_dir / app_name / 'Contents'
            contents.mkdir(parents=True)
            with (contents / 'Info.plist').open('wb') as fh:
                plistlib.dump({'CFBundleShortVersionString': version}, fh)

        def fake_runner(cmd, timeout=5.0):
            exe = Path(cmd[0]).name
            if exe == 'codex':
                return 0, 'codex-cli 0.167.0-alpha.3.2\n', ''
            if exe == 'claude':
                return 0, '2.1.330 (Claude Code)\n', ''
            if exe == 'agy':
                return 0, 'agy 1.5.14\n', ''
            return 1, '', 'not found'

        registry = HostRegistry(
            runner=fake_runner,
            home=root / 'home',
            path=str(bin_dir),
            applications_dirs=(apps_dir,),
            system_bin_dirs=(),
        )
        snap = registry.snapshot(refresh=True)
        self.assertEqual(set(snap['endpoints'].keys()), set(amodel.ENDPOINTS))
        for ep in ('codex_cli', 'codex_app', 'claude_cli', 'claude_app', 'antigravity_cli', 'antigravity_app'):
            self.assertEqual(snap['endpoints'][ep]['detection']['supported_status'], STATUS_SUPPORTED, ep)
        self.assertEqual(snap['endpoints']['trae']['detection']['supported_status'], STATUS_UNVERIFIED)


class OriginClassificationMatrixTests(unittest.TestCase):
    """Verify origin/endpoint/sub_origin classification for all 7 endpoints."""

    def test_all_seven_endpoints_classified(self):
        cases = [
            ({'provider': 'codex', 'originator': 'Codex Desktop'}, ('app', 'codex_app', None)),
            ({'provider': 'codex', 'originator': 'codex_cli_rs'}, ('cli', 'codex_cli', None)),
            ({'provider': 'codex', 'originator': 'codex_exec'}, ('sdk', 'codex_cli', None)),
            ({'provider': 'codex', 'created_by_board': True}, ('board', 'codex_cli', None)),
            ({'provider': 'claude', 'desktop_local_id': 'local_synthetic001'}, ('app', 'claude_app', None)),
            ({'provider': 'claude', 'entrypoint': 'claude-desktop'}, ('app', 'claude_app', None)),
            ({'provider': 'claude', 'entrypoint': 'cli'}, ('cli', 'claude_cli', None)),
            ({'provider': 'claude', 'entrypoint': 'sdk-cli'}, ('sdk', 'claude_cli', None)),
            ({'provider': 'claude', 'created_by_board': True}, ('board', 'claude_cli', None)),
            (
                {'provider': 'antigravity', 'transcript_path': '/tmp/.gemini/antigravity/brain/33333333-3333-4333-8333-333333333301/.system_generated/logs/transcript_full.jsonl'},
                ('app', 'antigravity_app', None),
            ),
            (
                {'provider': 'antigravity', 'transcript_path': '/tmp/.gemini/antigravity-ide/brain/33333333-3333-4333-8333-333333333302/.system_generated/logs/transcript_full.jsonl'},
                ('app', 'antigravity_app', 'ide'),
            ),
            (
                {'provider': 'antigravity', 'transcript_path': '/tmp/.gemini/antigravity-cli/brain/33333333-3333-4333-8333-333333333303/.system_generated/logs/transcript_full.jsonl'},
                ('cli', 'antigravity_cli', None),
            ),
            ({'provider': 'trae'}, ('app', 'trae', None)),
        ]
        seen_endpoints = set()
        for task_dict, expected in cases:
            info = resolve_session_origin(task_dict)
            self.assertEqual((info['origin'], info['endpoint'], info.get('sub_origin')), expected, task_dict)
            seen_endpoints.add(info['endpoint'])
        self.assertEqual(seen_endpoints, set(amodel.ENDPOINTS))
        # G1 routing invariant: antigravity_cli and IDE always route to cli even when global mode is app
        self.assertEqual(antigravity_transport_for_origin({'endpoint': 'antigravity_cli'}, 'app'), 'cli')
        self.assertEqual(antigravity_transport_for_origin({'endpoint': 'antigravity_app', 'sub_origin': 'ide'}, 'app'), 'cli')
        self.assertEqual(antigravity_transport_for_origin({'endpoint': 'antigravity_app'}, 'app'), 'app')


class CodexReplayTests(unittest.TestCase):
    """Replay Codex App, CLI, forked child splicing, and App Server approval/question events."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data_dir = self.root / 'data'
        self.sessions_dir = self.root / 'sessions'
        self.data_dir.mkdir()
        self.sessions_dir.mkdir()
        for p in (
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(paths, 'SESSIONS_DIR', self.sessions_dir),
            patch.object(session_hosts, 'DATA_DIR', self.data_dir),
            patch.object(session_hosts, 'DB', self.data_dir / 'session-hosts.sqlite3'),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_codex_app_cli_rollouts_tool_steps_stats_and_fork_merge(self):
        app_sid = '11111111-1111-4111-8111-111111111101'
        cli_sid = '11111111-1111-4111-8111-111111111102'
        fork_sid = '11111111-1111-4111-8111-111111111103'

        app_rollout = self.sessions_dir / f'rollout-2026-04-01-{app_sid}.jsonl'
        cli_rollout = self.sessions_dir / f'rollout-2026-04-01-{cli_sid}.jsonl'
        fork_rollout = self.sessions_dir / f'rollout-2026-04-01-{fork_sid}.jsonl'
        app_rollout.write_bytes((REPLAY_DIR / 'codex/app_rollout.jsonl').read_bytes())
        cli_rollout.write_bytes((REPLAY_DIR / 'codex/cli_rollout.jsonl').read_bytes())
        fork_rollout.write_bytes((REPLAY_DIR / 'codex/fork_child_rollout.jsonl').read_bytes())

        board = _FakeBoard()
        board.sessions[app_sid] = {'session_id': app_sid, 'provider': 'codex'}
        board.sessions[cli_sid] = {'session_id': cli_sid, 'provider': 'codex'}

        app_tr = _read_codex_transcript(board, app_sid)
        self.assertEqual(board.sessions[app_sid]['origin'], 'app')
        self.assertEqual(board.sessions[app_sid]['endpoint'], 'codex_app')
        self.assertEqual(len(app_tr['messages']), 3)
        self.assertEqual(app_tr['messages'][0]['role'], 'user')
        self.assertEqual(len(app_tr['messages'][0]['images']), 1)
        steps = app_tr['messages'][1]['tool_steps']
        self.assertEqual([s['kind'] for s in steps], ['command', 'edit', 'web'])
        self.assertEqual(steps[0]['name'], 'exec_command')
        self.assertIn('pytest -q', steps[0]['summary'])
        self.assertEqual(steps[1]['name'], 'apply_patch')
        self.assertEqual(steps[1]['summary'], 'app.py')
        self.assertEqual(steps[2]['name'], 'web_search')
        self.assertEqual(app_tr['messages'][2]['phase'], 'final_answer')
        self.assertEqual(app_tr['messages'][2]['reply_source'], 'app')

        # Verify rollout stats contract (model, effort, total_tokens, duration_ms)
        records = _load_jsonl('codex/app_rollout.jsonl')
        turn_ctx = next(r['payload'] for r in records if r['type'] == 'turn_context')
        tok_evt = next(r['payload'] for r in records if r['type'] == 'event_msg' and r['payload'].get('type') == 'token_count')
        done_evt = next(r['payload'] for r in records if r['type'] == 'event_msg' and r['payload'].get('type') == 'task_complete')
        self.assertEqual((turn_ctx['model'], turn_ctx['effort']), ('gpt-5.4', 'high'))
        self.assertEqual(tok_evt['info']['total_token_usage']['total_tokens'], 4820)
        self.assertEqual(done_evt['duration_ms'], 1850)
        self.assertIsNotNone(rollout_time(records[0]['timestamp']))

        # CLI rollout
        cli_tr = _read_codex_transcript(board, cli_sid)
        self.assertEqual(board.sessions[cli_sid]['origin'], 'cli')
        self.assertEqual(board.sessions[cli_sid]['endpoint'], 'codex_cli')
        self.assertEqual(cli_tr['messages'][-1]['reply_source'], 'cli')
        self.assertEqual(cli_tr['messages'][1]['tool_steps'][0]['kind'], 'read')

        # Forked child continuation merges seamlessly into root without duplicate sidebar row
        cli_continuations.bind_child(app_sid, 'codex', fork_sid, mode='fork', fork_msg_count=2, app_anchor_count=3)
        self.assertEqual(cli_continuations.root_for_child(fork_sid, 'codex'), app_sid)
        self.assertIn(fork_sid, cli_continuations.all_child_ids())
        merged = _read_codex_transcript(board, app_sid)
        self.assertEqual(len(merged['messages']), 6)
        self.assertEqual(merged['messages'][3]['role'], 'user')
        self.assertIn('补充一个空输入边界用例', merged['messages'][3]['text'])
        self.assertNotIn('<session-board-context-handoff>', merged['messages'][3]['text'])
        self.assertTrue(merged['messages'][3]['via_cli'])
        self.assertEqual(merged['messages'][5]['reply_source'], 'cli')
        self.assertIn('全部测试通过', merged['messages'][5]['text'])

    def test_codex_app_server_events_and_approvals_replay(self):
        store = ApprovalStore(self.data_dir / 'approvals.json')
        changes = []
        sent = []
        bridge = app_server_bridge.AppServerBridge(
            '11111111-1111-4111-8111-111111111101',
            'test prompt',
            lambda sid, **kw: changes.append(kw),
            self.data_dir / 'bridge.log',
            cwd='/workspace/demo-repo',
            permission_tier=apolicy.ASK,
            approval_store=store,
            endpoint='codex_cli',
        )
        bridge.send = lambda msg: sent.append(msg)

        events = _load_jsonl('codex/app_server_events.jsonl')
        for evt in events:
            if evt.get('method') == 'item/tool/requestUserInput':
                # Run question request in a worker thread and answer it cleanly
                q_thread = threading.Thread(target=bridge.handle_message, args=(evt,), daemon=True)
                q_thread.start()
                for _ in range(50):
                    if bridge.pending_questions():
                        break
                    threading.Event().wait(0.01)
                pending = bridge.pending_questions()
                self.assertEqual(len(pending), 1)
                bridge.answer_question({'question_id': pending[0]['id'], 'answers': {'q_env': '测试环境'}})
                q_thread.join(timeout=3.0)
                self.assertFalse(q_thread.is_alive())
            else:
                bridge.handle_message(evt)
                if evt.get('id') in (101, 102):
                    ticket = store.get(bridge.tickets[-1])
                    self.assertIsNotNone(ticket)
                    if evt['id'] == 101:
                        self.assertEqual(ticket['kind'], 'command')
                        self.assertIn('network:https://api.example.test', ticket['risk']['flags'])
                        store.decide(ticket['id'], amodel.ALLOW_ONCE, decided_by={'via': 'local'})
                    else:
                        self.assertEqual(ticket['kind'], 'file_change')
                        self.assertEqual(ticket['detail']['files'][0]['path'], '/workspace/demo-repo/src/app.py')
                        store.decide(ticket['id'], amodel.ALLOW_SESSION, decided_by={'via': 'local'})

        self.assertTrue(bridge.completed)
        self.assertIn('已完成健康检查与配置更新', bridge.latest_agent_text)
        by_id = {m['id']: m['result'] for m in sent if 'id' in m and 'result' in m}
        self.assertEqual(by_id[101], {'decision': 'accept'})
        self.assertEqual(by_id[102], {'decision': 'acceptForSession'})
        self.assertEqual(by_id[103]['answers']['q_env']['answers'], ['测试环境'])


class ClaudeReplayTests(unittest.TestCase):
    """Replay Claude Desktop, CLI, SDK-CLI, fork splicing, and stdio control frames."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data_dir = self.root / 'data'
        self.projects_dir = self.root / 'claude_projects'
        self.desktop_dir = self.root / 'claude_desktop'
        self.data_dir.mkdir()
        (self.projects_dir / '-workspace-demo-repo').mkdir(parents=True)
        (self.desktop_dir / 'org1' / 'proj1').mkdir(parents=True)
        for p in (
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(claude_sessions, 'PROJECTS_DIR', self.projects_dir),
            patch.object(claude_sessions, 'DESKTOP_SESSIONS_DIR', self.desktop_dir),
            patch.object(claude_sessions, '_paths', {}),
            patch.object(session_hosts, 'DATA_DIR', self.data_dir),
            patch.object(session_hosts, 'DB', self.data_dir / 'session-hosts.sqlite3'),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_claude_app_cli_sdk_transcripts_stats_and_fork_merge(self):
        app_native = '22222222-2222-4222-8222-222222222201'
        cli_native = '22222222-2222-4222-8222-222222222202'
        fork_native = '22222222-2222-4222-8222-222222222203'
        sdk_native = '22222222-2222-4222-8222-222222222205'

        meta_dst = self.desktop_dir / 'org1' / 'proj1' / 'local_synthetic001.json'
        meta_dst.write_bytes((REPLAY_DIR / 'claude/app_desktop_meta.json').read_bytes())
        meta = claude_sessions.desktop_metadata(self.desktop_dir)
        self.assertEqual(meta[app_native]['desktop_local_id'], 'local_synthetic001')
        self.assertEqual(meta[app_native]['title'], '合成 Claude 桌面会话')
        self.assertFalse(meta[app_native]['archived'])

        proj = self.projects_dir / '-workspace-demo-repo'
        (proj / f'{app_native}.jsonl').write_bytes((REPLAY_DIR / 'claude/app_transcript.jsonl').read_bytes())
        (proj / f'{cli_native}.jsonl').write_bytes((REPLAY_DIR / 'claude/cli_transcript.jsonl').read_bytes())
        (proj / f'{sdk_native}.jsonl').write_bytes((REPLAY_DIR / 'claude/sdk_cli_transcript.jsonl').read_bytes())
        (proj / f'{fork_native}.jsonl').write_bytes((REPLAY_DIR / 'claude/fork_child_transcript.jsonl').read_bytes())

        app_sid = session_hosts.register('claude', app_native, '/workspace/demo-repo')
        cli_sid = session_hosts.register('claude', cli_native, '/workspace/demo-repo')
        sdk_sid = session_hosts.register('claude', sdk_native, '/workspace/demo-repo')

        board = _FakeBoard()
        board.sessions[app_sid] = {
            'session_id': app_sid,
            'provider': 'claude',
            'native_session_id': app_native,
            'desktop_local_id': meta[app_native]['desktop_local_id'],
            'status': 'completed',
        }
        board.sessions[cli_sid] = {
            'session_id': cli_sid,
            'provider': 'claude',
            'native_session_id': cli_native,
            'status': 'completed',
        }
        board.sessions[sdk_sid] = {
            'session_id': sdk_sid,
            'provider': 'claude',
            'native_session_id': sdk_native,
            'status': 'completed',
        }

        app_tr = read_claude_transcript(board, app_sid)
        self.assertEqual(board.sessions[app_sid]['endpoint'], 'claude_app')
        self.assertEqual(len(app_tr['messages'][0]['images']), 1)
        all_steps = [s for m in app_tr['messages'] for s in (m.get('tool_steps') or ())]
        self.assertEqual([(s['name'], s['kind']) for s in all_steps], [('Read', 'read'), ('Bash', 'command')])
        final_msg = app_tr['messages'][-1]
        self.assertEqual(final_msg['phase'], 'final_answer')
        self.assertEqual(final_msg['next_step']['ask'], '是否需要将其调整为可配置环境变量？')
        self.assertEqual(final_msg['next_step']['actions'][0]['app_action'], 'verify')

        # Token/model/effort extraction
        app_stats = claude_sessions.turn_stats(proj / f'{app_native}.jsonl')
        self.assertEqual(app_stats['model'], 'claude-opus-4-6')
        self.assertEqual(app_stats['effort'], 'high')
        self.assertEqual(app_stats['last_turn_tokens'], 4450)

        cli_tr = read_claude_transcript(board, cli_sid)
        self.assertEqual(board.sessions[cli_sid]['origin'], 'cli')
        self.assertEqual(board.sessions[cli_sid]['endpoint'], 'claude_cli')
        self.assertEqual(cli_tr['messages'][-1]['tool_steps'][0]['kind'], 'search')
        self.assertEqual(claude_sessions.turn_stats(proj / f'{cli_native}.jsonl')['last_turn_tokens'], 1480)

        read_claude_transcript(board, sdk_sid)
        self.assertEqual(board.sessions[sdk_sid]['origin'], 'sdk')
        self.assertEqual(board.sessions[sdk_sid]['endpoint'], 'claude_cli')
        self.assertEqual(claude_sessions.turn_stats(proj / f'{sdk_native}.jsonl')['effort'], 'low')

        # Forked child seamlessly spliced into App root & hidden from sidebar
        cli_continuations.bind_child(app_sid, 'claude', fork_native, mode='fork', fork_msg_count=2, app_anchor_count=3)
        self.assertEqual(cli_continuations.root_for_child(fork_native, 'claude'), app_sid)
        self.assertIn(session_hosts.canonical('claude', fork_native), cli_continuations.all_child_ids())
        merged = read_claude_transcript(board, app_sid)
        self.assertTrue(any(m.get('via_cli') and '环境变量覆盖' in m.get('text', '') for m in merged['messages']))
        self.assertTrue(any(
            s['name'] == 'Edit' and s['kind'] == 'edit'
            for m in merged['messages'] for s in (m.get('tool_steps') or ())
        ))

    def test_claude_stdio_control_frames_replay(self):
        store = ApprovalStore(self.data_dir / 'approvals.json')
        frames = _load_jsonl('claude/stdio_control_frames.jsonl')
        stdout = _QueueTextStream()
        responses = []
        done_event = threading.Event()
        opened_tickets = []

        def on_store_event(evt):
            if evt['type'] == 'approval.created':
                ticket = evt['ticket']
                opened_tickets.append(ticket)
                if ticket['tool'] == 'Bash':
                    store.decide(ticket['id'], amodel.ALLOW_SESSION, decided_by={'via': 'local'})

        unsub = store.subscribe(on_store_event)
        self.addCleanup(unsub)

        proc_holder = {}

        def on_stdin_line(line):
            msg = json.loads(line)
            responses.append(msg)
            if msg.get('type') == 'user':
                # Feed system init + bash control_request first
                stdout.push_line(frames[0])
                stdout.push_line(frames[1])
            elif msg.get('type') == 'control_response' and msg.get('response', {}).get('request_id') == 'req-perm-bash-1':
                # Now feed the edit request, immediately cancel it, then assistant + result
                stdout.push_line(frames[2])
                stdout.push_line(frames[3])
                stdout.push_line(frames[4])
                stdout.push_line(frames[5])
                proc_holder['proc'].finish(0)

        stdin = _CaptureStdin(on_write=on_stdin_line)
        fake_proc = _FakeProcess(stdin, stdout)
        proc_holder['proc'] = fake_proc

        changes = []

        def on_change(_sid, **vals):
            changes.append(vals)
            if vals.get('status') in ('completed', 'failed'):
                done_event.set()

        runner = cli_turn_runner.CliTurnRunner(
            'claude',
            root_session_id='root-claude-replay',
            cwd='/workspace/demo-repo',
            command=['fake-claude', '-p'],
            prompt='请检查状态',
            permission_tier=apolicy.ASK,
            stdio_control=True,
            approval_store=store,
            endpoint='claude_cli',
            on_change=on_change,
            popen=lambda *a, **kw: fake_proc,
        )
        runner.start()
        self.assertTrue(done_event.wait(5.0), f'runner timed out; changes={changes}')
        self.assertEqual(runner.native_session_id, '22222222-2222-4222-8222-222222222204')
        self.assertEqual(runner.detected_model, 'claude-sonnet-4-6')
        self.assertIn('已完成控制帧回放与状态检查', runner.latest_text)

        ctrl_resps = [r for r in responses if r.get('type') == 'control_response']
        self.assertEqual(len(ctrl_resps), 1)
        body = ctrl_resps[0]['response']['response']
        self.assertEqual(body['behavior'], 'allow')
        # Security invariant: userSettings suggestion rewritten to session-only
        self.assertEqual(body['updatedPermissions'][0]['destination'], 'session')

        # Edit ticket was superseded by control_cancel_request
        edit_tickets = [t for t in opened_tickets if t['tool'] == 'Edit']
        self.assertEqual(len(edit_tickets), 1)
        self.assertEqual(store.get(edit_tickets[0]['id'])['state'], amodel.SUPERSEDED)


class AntigravityReplayTests(unittest.TestCase):
    """Replay Antigravity Desktop 2.0, IDE, CLI, handoff splicing, ProtoJSON hooks, and ACP."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data_dir = self.root / 'data'
        self.gemini_home = self.root / '.gemini'
        self.data_dir.mkdir()
        self.gemini_home.mkdir()
        for p in (
            patch.object(paths, 'DATA_DIR', self.data_dir),
            patch.object(antigravity_sessions, 'GEMINI_HOME', self.gemini_home),
            patch.object(antigravity_sessions, '_paths', {}),
            patch.object(session_hosts, 'DATA_DIR', self.data_dir),
            patch.object(session_hosts, 'DB', self.data_dir / 'session-hosts.sqlite3'),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _install_brain_fixture(self, app_dir, native_id, fixture_rel):
        brain_dir = self.gemini_home / app_dir / 'brain' / native_id
        logs_dir = brain_dir / '.system_generated' / 'logs'
        logs_dir.mkdir(parents=True)
        (brain_dir / 'attached-sample.png').write_bytes(PNG_1X1)
        raw = (REPLAY_DIR / fixture_rel).read_text(encoding='utf-8').replace('/__BRAIN_DIR__', str(brain_dir))
        dst = logs_dir / 'transcript_full.jsonl'
        dst.write_text(raw, encoding='utf-8')
        return dst, brain_dir

    def test_antigravity_desktop_ide_cli_and_handoff_merge(self):
        desk_id = '33333333-3333-4333-8333-333333333301'
        ide_id = '33333333-3333-4333-8333-333333333302'
        cli_id = '33333333-3333-4333-8333-333333333303'
        child_id = '33333333-3333-4333-8333-333333333304'

        desk_path, _ = self._install_brain_fixture('antigravity', desk_id, 'antigravity/desktop_transcript_full.jsonl')
        ide_path, _ = self._install_brain_fixture('antigravity-ide', ide_id, 'antigravity/ide_transcript_full.jsonl')
        cli_path, _ = self._install_brain_fixture('antigravity-cli', cli_id, 'antigravity/cli_transcript_full.jsonl')
        self._install_brain_fixture('antigravity-cli', child_id, 'antigravity/cli_handoff_child.jsonl')

        desk_sid = session_hosts.register('antigravity', desk_id, '/workspace/demo-repo')
        ide_sid = session_hosts.register('antigravity', ide_id, '/workspace/demo-repo')
        cli_sid = session_hosts.register('antigravity', cli_id, '/workspace/demo-repo')

        board = _FakeBoard()
        for sid, nid, pth in ((desk_sid, desk_id, desk_path), (ide_sid, ide_id, ide_path), (cli_sid, cli_id, cli_path)):
            task = {'session_id': sid, 'provider': 'antigravity', 'native_session_id': nid, 'status': 'completed'}
            apply_session_origin(task, transcript_path=str(pth))
            board.sessions[sid] = task
            board.antigravity_transcripts[sid] = str(pth)

        self.assertEqual((board.sessions[desk_sid]['origin'], board.sessions[desk_sid]['endpoint'], board.sessions[desk_sid].get('sub_origin')),
                         ('app', 'antigravity_app', None))
        self.assertEqual((board.sessions[ide_sid]['origin'], board.sessions[ide_sid]['endpoint'], board.sessions[ide_sid].get('sub_origin')),
                         ('app', 'antigravity_app', 'ide'))
        self.assertEqual((board.sessions[cli_sid]['origin'], board.sessions[cli_sid]['endpoint']),
                         ('cli', 'antigravity_cli'))

        desk_tr = read_antigravity_transcript(board, desk_sid)
        self.assertEqual(len(desk_tr['messages']), 4)
        self.assertEqual(len(desk_tr['messages'][0]['images']), 1)
        # Verify attached image reads back safely from brain directory
        img_meta = board.transcripts[desk_sid]['images'][(0, 0)]
        img_loaded = antigravity_sessions.read_image(img_meta[1], img_meta[2], gemini_home=self.gemini_home)
        self.assertIsNotNone(img_loaded)
        self.assertEqual(img_loaded[1], PNG_1X1)
        # Tool steps + retry error + final answer
        self.assertEqual([(s['name'], s['kind']) for s in desk_tr['messages'][1]['tool_steps']],
                         [('read_file', 'read'), ('run_command', 'command')])
        self.assertIn('系统重试/异常', desk_tr['messages'][2]['text'])
        self.assertEqual(desk_tr['messages'][3]['phase'], 'final_answer')
        self.assertEqual(desk_tr['messages'][3]['reply_source'], 'app')

        ide_tr = read_antigravity_transcript(board, ide_sid)
        self.assertEqual(ide_tr['messages'][1]['tool_steps'][0]['name'], 'view_file')

        cli_tr = read_antigravity_transcript(board, cli_sid)
        self.assertEqual(cli_tr['messages'][-1]['reply_source'], 'cli')
        self.assertEqual(cli_tr['messages'][1]['tool_steps'][0]['kind'], 'search')

        # Handoff child merges seamlessly into Desktop root without duplicate sidebar item
        cli_continuations.bind_child(desk_sid, 'antigravity', child_id, mode='handoff', fork_msg_count=0, app_anchor_count=4)
        self.assertEqual(cli_continuations.root_for_child(child_id, 'antigravity'), desk_sid)
        self.assertIn(session_hosts.canonical('antigravity', child_id), cli_continuations.all_child_ids())
        merged = read_antigravity_transcript(board, desk_sid)
        self.assertEqual(len(merged['messages']), 7)
        self.assertTrue(merged['messages'][4]['via_cli'])
        self.assertNotIn('<session-board-context-handoff>', merged['messages'][4]['text'])
        self.assertEqual(merged['messages'][5]['tool_steps'][0]['kind'], 'edit')
        self.assertEqual(merged['messages'][6]['reply_source'], 'cli')

    def test_antigravity_protojson_hooks_replay(self):
        desk_id = '33333333-3333-4333-8333-333333333301'
        dst, _ = self._install_brain_fixture('antigravity', desk_id, 'antigravity/desktop_transcript_full.jsonl')
        raw_lines = (REPLAY_DIR / 'antigravity/hooks_protojson.jsonl').read_text(encoding='utf-8').replace(
            '/__GEMINI_HOME__', str(self.gemini_home)
        ).splitlines()
        normalized = [antigravity_hook_dispatch.normalize(json.loads(line), gemini_home=self.gemini_home)
                      for line in raw_lines if line.strip()]
        self.assertEqual([e['hook_event_name'] for e in normalized],
                         ['SessionStart', 'PreInvocation', 'PreToolUse', 'PostToolUse', 'Stop'])
        self.assertEqual(normalized[0]['transcript_path'], str(dst.resolve()))
        self.assertEqual(normalized[1]['prompt'], '请核对 docs/design/demo.md 并验证截图。')
        self.assertEqual(normalized[2]['tool_name'], 'run_command')
        self.assertTrue(normalized[4]['fully_idle'])
        self.assertIsNone(normalized[4]['error'])

    def test_antigravity_acp_session_and_permission_replay(self):
        store = ApprovalStore(self.data_dir / 'approvals.json')
        frames = _load_jsonl('antigravity/acp_session_frames.jsonl')
        responses_by_method = {f['for_method']: f['result'] for f in frames if f['direction'] == 'agent_response'}
        stream_events = [f for f in frames if f['direction'] != 'agent_response']

        stdout = _QueueTextStream()
        sent_to_agent = []
        done = threading.Event()
        opened = []

        def on_store_event(evt):
            if evt['type'] == 'approval.created':
                opened.append(evt['ticket'])
                store.decide(evt['ticket']['id'], amodel.ALLOW_ONCE, decided_by={'via': 'local'})

        unsub = store.subscribe(on_store_event)
        self.addCleanup(unsub)

        proc_holder = {}
        prompt_rid = [None]

        def on_stdin_line(line):
            msg = json.loads(line)
            sent_to_agent.append(msg)
            method = msg.get('method')
            rid = msg.get('id')
            if method in responses_by_method and method != 'session/prompt':
                stdout.push_line({'jsonrpc': '2.0', 'id': rid, 'result': responses_by_method[method]})
            elif method == 'session/prompt':
                prompt_rid[0] = rid
                # Push session_info_update, tool_call, and request_permission
                for item in stream_events[:3]:
                    stdout.push_line(item['message'])
            elif rid == 701 and 'result' in msg:
                # Permission answered: push completion updates & prompt result
                for item in stream_events[3:]:
                    stdout.push_line(item['message'])
                stdout.push_line({'jsonrpc': '2.0', 'id': prompt_rid[0], 'result': responses_by_method['session/prompt']})
                proc_holder['proc'].finish(0)

        stdin = _CaptureStdin(on_write=on_stdin_line)
        fake_proc = _FakeProcess(stdin, stdout)
        proc_holder['proc'] = fake_proc

        def on_change(_sid, **vals):
            if vals.get('status') in ('completed', 'failed'):
                done.set()

        runner = agy_acp.AcpTurnRunner(
            root_session_id='root-agy-acp',
            cwd=str(self.root),
            prompt='运行测试并汇报',
            tier=apolicy.ASK,
            model='gemini-3-pro',
            effort='high',
            command=['fake-agy', 'acp'],
            store=store,
            on_change=on_change,
            popen=lambda *a, **kw: fake_proc,
        )
        runner.start()
        self.assertTrue(done.wait(5.0))
        self.assertEqual(runner.native_session_id, '33333333-3333-4333-8333-333333333309')
        self.assertEqual(runner.title, '合成 ACP 会话')
        self.assertEqual(runner.stop_reason, 'end_turn')
        self.assertTrue(runner.effort_applied)
        self.assertEqual(runner.context_usage, {'used': 2400, 'size': 1000000})
        self.assertIn('ACP 回放执行完成', runner.latest_text)
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]['kind'], 'command')
        perm_reply = next(m for m in sent_to_agent if m.get('id') == 701)
        self.assertEqual(perm_reply['result'], {'outcome': {'outcome': 'selected', 'optionId': 'opt_allow_once'}})


class TraeReplayTests(unittest.TestCase):
    """Replay TRAE hook sequence and native transcript recovery contract."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data_dir = self.root / 'data'
        self.data_dir.mkdir()
        for p in (
            patch.object(session_hosts, 'DATA_DIR', self.data_dir),
            patch.object(session_hosts, 'DB', self.data_dir / 'session-hosts.sqlite3'),
            patch.object(trae_native_bridge, 'notify', return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_trae_hook_sequence_and_transcript_recovery(self):
        expected = json.loads((REPLAY_DIR / 'trae/native_transcript_recovery.json').read_text(encoding='utf-8'))
        events = _load_jsonl('trae/hooks_sequence.jsonl')

        pretool_seen = None
        sid = None
        for raw in events:
            if raw.get('expect_error'):
                with self.assertRaises(ValueError):
                    trae_hook_dispatch.dispatch(raw)
                continue
            event, response = trae_hook_dispatch.dispatch(raw)
            self.assertIsNone(response)
            sid = event['session_id']
            if raw['hook_event_name'] == 'PreToolUse':
                pretool_seen = event

        self.assertIsNotNone(sid)
        self.assertEqual(pretool_seen['tool_name'], expected['normalized_pretool_name'])

        recovered = session_hosts.transcript(sid)
        self.assertEqual(recovered['source'], expected['expected_source'])
        self.assertEqual(recovered['history_scope'], expected['expected_history_scope'])
        self.assertEqual(len(recovered['messages']), len(expected['expected_messages']))
        for actual, exp in zip(recovered['messages'], expected['expected_messages']):
            self.assertEqual(actual['role'], exp['role'])
            self.assertEqual(actual['text'], exp['text'])
            self.assertEqual(actual['phase'], exp['phase'])
            if 'reply_source' in exp:
                self.assertEqual(actual.get('reply_source'), exp['reply_source'])


class WeeklySmokeContractTests(unittest.TestCase):
    """Verify tools/weekly_host_smoke.py offline contract mode and real-host gating."""

    def test_offline_contracts_pass_and_real_host_gate_enforced(self):
        report = weekly_host_smoke.check_contracts()
        self.assertTrue(report['ok'], report.get('errors'))
        self.assertEqual(set(report['endpoints'].keys()), set(amodel.ENDPOINTS))
        for rel, info in report['fixtures'].items():
            self.assertTrue(info['exists'], rel)
            self.assertTrue(info['valid'], rel)
            self.assertTrue(info['sanitized'], rel)

        # Without TATAI_REAL_HOST_TESTS=1, default mode skips cleanly (exit 0), --live-minimal refuses (exit 2)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TATAI_REAL_HOST_TESTS', None)
            buf = io.StringIO()
            with patch('sys.stdout', buf):
                rc_skip = weekly_host_smoke.main([])
            self.assertEqual(rc_skip, 0)
            self.assertEqual(json.loads(buf.getvalue())['mode'], 'skipped')

            buf2 = io.StringIO()
            with patch('sys.stdout', buf2):
                rc_live = weekly_host_smoke.main(['--live-minimal'])
            self.assertEqual(rc_live, 2)
            self.assertFalse(json.loads(buf2.getvalue())['ok'])

            buf3 = io.StringIO()
            with patch('sys.stdout', buf3):
                rc_contracts = weekly_host_smoke.main(['--check-contracts'])
            self.assertEqual(rc_contracts, 0)
            self.assertTrue(json.loads(buf3.getvalue())['ok'])


if __name__ == '__main__':
    unittest.main()
